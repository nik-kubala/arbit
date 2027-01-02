# Surebet Phase B — Izolovaný nasadzovací blueprint pre `proxmox2`

> **OFFLINE postup pre operátorov a vývojárov.** Šablóny majú `PHASE_B_LIVE_EXECUTION=0`.
> Po štarte nechaj aj `live_enabled=0`. Stav hostiteľa over samostatne.
> Inštalácia, úspešný preflight ani štart socketu nedávajú súhlas na podanie.

---

## 1. Prehľad súborov v `deploy/phase-b/`

| Súbor | Účel |
|---|---|
| `provision-phase-b.sh` | Idempotentná príprava izolovaného účtu `surebet-exec`, adresárov (`0750`/`0700`), skriptov a `systemd` šablón. Predvolený režim je `--dry-run`; zmeny na serveri vyžadujú explicitné `--apply` ako `root`. |
| `systemd/surebet-phase-b.slice` | Vyhradený cgroup slice pre celý Phase B stack: `MemoryHigh=3584M`, `MemoryMax=4G`, `MemorySwapMax=0`, `CPUWeight=10`, `IOWeight=10`, `TasksMax=1024` (zámerne **bez** `CPUQuota=`). |
| `systemd/surebet-phase-b-exec.service` | Staršia jednorazová kontrola (`Type=oneshot`, `--preflight-only`). Nespúšťa adaptér ani brokera. |
| `pilot-broker/phaseb-exec-broker` | Samostatný RPC broker pilota aktivovaný cez `surebet-phase-b-exec-broker.socket`. Správa cez `phaseb-exec-units`. |
| `systemd/surebet-phase-b-xvfb.service` | On-demand `Xvfb` displej `:99` so `StopWhenUnneeded=yes`, `BindsTo=surebet-server-collection-guard.service`, `Nice=10` (0 RAM v nečinnosti). |
| `systemd/surebet-phase-b-vnc.service` | On-demand `x11vnc` výhradne na `127.0.0.1:5999` cez SSH tunel s povinným `-rfbauth`, `-forever -shared -timeout 300`, `RuntimeMaxSec=1800`, `BindsTo=surebet-server-collection-guard.service`, `Nice=10` a jadrovým `IPAddressDeny=any` + `IPAddressAllow=localhost`. |
| `env/phase-b.env.example` | Šablóna `/etc/surebet-phase-b/phase-b.env` (bez tajomstiev, `PHASE_B_LIVE_EXECUTION=0`, `SUREBET_PHASE_B_ALLOW_DIRECT=0`, `PREFILL_PROXY_FAIL_CLOSED=1`). |
| `env/proxy.json.example` | Šablóna `/etc/surebet-phase-b/proxy.json` s nezávislým záznamom pre každú zo 7 stávkových kancelárií (`<redacted>` zástupné hodnoty). |
| `bin/phase-b-proxy-guard.sh` | Fail-closed preflight validátor `prefill_proxy` konfigurácie (práva `0600`/`0400`, zákaz `DIRECT`, zákaz neupravených `<redacted>`, redigovaný výstup bez hesiel). |
| `bin/phase-b-kill-switch-check.sh` | Kontrola nastavení, časovo obmedzeného súhlasu root, voľnej RAM a CPU PSI. |
| `bin/phase-b-exec-entrypoint.sh` | Vstupný bod služby; overí proxy guard aj kill-switch a v tomto offline blueprinte vždy zablokuje živé podávanie stávok. |
| `bin/phase-b-xvfb-run.sh` | Spúšťač `Xvfb :99` s náhodným `MIT-MAGIC-COOKIE-1` (`umask 077`, `-nolisten tcp`, bez `-ac`). |
| `bin/phase-b-vnc-helper.sh` | Operátorský helper pre on-demand VNC (`run`, `start`, `stop`, `status`, `init-passwd`, `tunnel-cmd`, podpora `--dry-run`). |
| `verify-offline.sh` & `test_deploy_phase_b.py` | Offline statický lint (`bash -n`, voliteľne `shellcheck`) a behaviorálna testovacia sada (Python `3.11`–`3.15`, bez root a bez siete). |

Existujúce súbory v `deploy/systemd/`, `deploy/production/`, `deploy/env/`, `deploy/install.sh` a `deploy/housekeeping.sh` ostávajú **úplne nedotknuté**.

---

## 2. Architektúra a izolácia od produkčných zberačov (`surebet-server`)

Phase B beží v prísne oddelenej bezpečnostnej zóne od PREMATCH/LIVE zberačov:

1. **Vyhradený neprivilegovaný účet:**
   - Používateľ a skupina `surebet-exec:surebet-exec` (`--system`, `--shell /usr/sbin/nologin`, domovský adresár `/var/lib/surebet-phase-b`).
   - Nulové doplnkové skupiny — `provision-phase-b.sh` tvrdo odmietne členstvo v `surebet-server`, `sudo`, `wheel`, `docker`, `adm`, `shadow`, `disk`, `kvm`, `libvirt`, `root`.
2. **Oddelená adresárová štruktúra a práva:**
   - `/opt/surebet-phase-b` (`0755 root:root`) — nemenný kód, skripty a venv.
   - `/var/lib/surebet-phase-b` (`0750 surebet-exec:surebet-exec`) + súkromné podadresáre `journal`, `profiles`, `x11`, `vnc`, `locks`, `logs`, `tmp` (`0700 surebet-exec:surebet-exec`).
   - `/run/surebet-phase-b` (`0750 surebet-exec:surebet-exec`) — behové zámky služby (`RuntimeDirectory=surebet-phase-b`).
   - `/etc/surebet-phase-b` (`0750 root:surebet-exec`) — konfiguračný adresár neprístupný pre `surebet-server`.
   - `/etc/surebet-phase-b/kill-switch` (`0750 root:surebet-exec`) — vlastní `root`, takže proces `surebet-exec` nemôže vytvoriť ani pozmeniť arm súbor.
3. **Jadrová izolácia (`systemd` sandbox):**
   - Každá Phase B jednotka má `InaccessiblePaths=/var/lib/surebet-server /etc/surebet-server /run/surebet-server /opt/surebet-server`, takže ani pri prípadnom uvoľnení UNIX práv na strane zberačov Phase B nevidí ich dáta, cookies, proxy ani databázy.
   - Tvrdý sandbox: `NoNewPrivileges=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectKernelLogs=yes`, `ProtectControlGroups=yes`, `ProtectClock=yes`, `ProtectHostname=yes`, `RestrictSUIDSGID=yes`, `RestrictRealtime=yes`, `LockPersonality=yes`, prázdne `CapabilityBoundingSet=` a obmedzené `RestrictAddressFamilies=`.
4. **Žiadne kolízie portov ani X11 displejov s `surebet-server`:**
   - Existujúci `surebet-server` používa displeje `:91`, `:92`, `:93` a VNC porty `5901`–`5903`.
   - Phase B používa výhradne displej `:99` a VNC port `5999`; skripty `phase-b-xvfb-run.sh` aj `phase-b-vnc-helper.sh` kolízne čísla tvrdo odmietnu.

---

## 3. Rozpočet zdrojov `proxmox2` a ochrana prahu `8 GiB` Guard STOP

Prahy v `surebet/server/collection_guard.py` (pred nasadením over aj bežiacu revíziu):

- **`MemAvailable < 8 GiB`** → okamžitý **STOP** celého produkčného zberu.
- **Swap-out (zmena `pswpout`)** → okamžitý **STOP**.
- **CPU PSI `some avg10`** ≥ 42 % (8×3 s) / ≥ 60 % okamžite → **STOP**.
- **Memory PSI `some avg10`** ≥ 3 % (3×3 s) / ≥ 5 % okamžite → **STOP**.
- **Watchdog:** 15 s.

Ochrana tohto rozpočtu pre Phase B má štyri vrstvy:

1. **Tvrdý cgroup slice (`surebet-phase-b.slice`) aj limity na `surebet-phase-b-exec.service`:**
   - `MemoryHigh=3584M` (mäkký throttle pri 3,5 GiB) a `MemoryMax=4G` (tvrdý strop 4 GiB pre celý Phase B stack dokopy vrátane on-demand Xvfb/VNC).
   - `MemorySwapMax=0` (nulový swap, aby Phase B nikdy nespustil `pswpout` STOP guardu).
   - **Prísny zákaz `CPUQuota=`** (cgroup v2 CFS throttling umelo zvyšoval celosystémové CPU PSI na `proxmox2` až na `40.06%` a spúšťal Guard STOP). Nižšia priorita voči zberačom (`CPUWeight=20`) je vynútená cez `CPUWeight=10`, `IOWeight=10` a `Nice=10` na službách.
   - `OOMPolicy=kill` a `OOMScoreAdjust=500` (pri pamäťovom tlaku jadro ukončí Phase B skôr než zberače alebo guard).
2. **Master kontrola a prijatie pokusu v exec brokeri:** `MemAvailable ≥ 9 GiB` (9 437 184 KiB)
   a CPU PSI `some avg10 < 35 %`. Chýbajúca či nejednoznačná metrika blokuje prijatie.
   Rezerva nad STOP zberu je 1 GiB. Strop cgroup ju negarantuje počas behu.
   Samostatné prísnejšie limity pre WARM, read-only relácie a VNC zostávajú v platnosti.
3. **Väzba na `surebet-server-collection-guard.service`:**
   - Služby `exec`, `xvfb`, `vnc` majú `BindsTo=surebet-server-collection-guard.service` a `After=surebet-server-collection-guard.service`. Exec **broker** má osobitný postup nižšie.
4. **Žiadne automatické reštarty (`Restart=no`):**
   - Zabráni reštartovej slučke pod tlakom aj zakázanému opakovanému podaniu po `*_UNCERTAIN`.

---

### Exec broker: samostatný postup operátora

Socket aj služba vyžadujú schválený aktívny guard (`Requisite` + `After`). Socket viaže `admitted`
na rovnaký inode ako odkaz `active` na proces guardu. Výmena guardu starý socket neodistí.
`StopPropagatedFrom` pokrýva príkaz STOP. Pri samovoľnom zániku guardu jeho `ExecStopPost`
zaradí zastavenie oboch jednotiek bez čakania.

- **Automatický STOP:** po strate guardu broker odmieta nové pokusy. Iba v2 s už prijatým
  `attempt_id`, plánom a otvoreným auditom môže pokračovať v príprave, podaní a potvrdení
  vrátane štartu potrebného prehliadača. Rozpracovaný `start_attempt` toto právo nezíska.
  Mikrorežim zablokuje aj prípravu a stisky. Na dokončenie ostáva audit, overené čistenie
  a ukončenie. Po doručení stisku je prípustné jediné čítanie čakajúceho tiketu.
  Storno vyžaduje preukázanú prvú nohu, zachovaný termín a neprítomnosť neistého či prijatého
  druhého podania. Pri doklade o storne bez vratky sú možné najviac dve čítania do 15 s.
- **Čas na dokončenie:** `surebet/server/phase_b_guard.py` v `ExecStop` sleduje proces cez Linux
  `pidfd` a predlžuje čakanie systemd najviac 150 s. Skoršie termíny tiketu ostávajú záväzné.
  Dokončenie pri páde, OOM, vypršaní času či strate spojenia nie je zaručené.
- **Núdzový STOP:** `phaseb-exec-units stop --apply` preruší aj toto čakanie. Po `ExecStop`
  môže systemd poslať SIGTERM celej cgroup a po 15 s SIGKILL. Pri neistote zachovaj HALT
  a vypnuté LIVE, over stav oboch nôh a neopakuj podanie ani storno. Chýbajúca odpoveď
  nepotvrdzuje zamietnutie.

Session, audit a PREMATCH majú vlastný životný cyklus.
Samostatný exec broker potrebuje pre súbežné profily a obsluhu RPC aj rezervu vlákien
(`TasksMax=1024`). Pred aktiváciou over aj kapacitu nadradeného slice a `pids.events`.
Pri prechode z dočasnej úpravy kapacity po overenom STOP archivuj iba vlastné
`50-TasksMax.conf` z runtime konfigurácie, načítaj jednotky znova a over ich zhodu.
Po prepnutí vydania skontroluj aj prípadné staré verziové drop-iny exec služby.
Kým sa obsah `current` nezhoduje s celým schváleným vydaním, ich väzby neodstraňuj.

Použi `pilot-broker/phaseb-exec-units AKCIA` z overenej verzie Phase B (systemd ≥ 249). Bez `--apply`
je to iba náhľad. Skutočná zmena vyžaduje root, súhlas vlastníka, zálohu jednotiek a kontrolu návratu.

1. Po STOP najprv uchovaj dôkazy. `stop --apply` odstaví exec aj čítač rezervácií aj bez guardu.
   Zachová `failed` aj pri `trigger-limit-hit`. Pri `inactive` aj `failed` vyžaduje pre oba páry
   stabilný stav bez čakajúcej úlohy, riadiaceho PID, hlavného PID služby a procesov v cgroup v2. Obe cesty socketov musia
   chýbať v súborovom systéme aj v `/proc/1/net/unix`. Platí aj po `daemon-reload`, pri maske či
   chýbajúcej jednotke. Neúplný alebo meniaci sa dôkaz ponechá blokáciu štartu.
2. `install --apply` pri odstavenom zbere nahradí všetky štyri jednotky a pridá guardu `60-phase-b-exec.conf`.
   Nespúšťa ich. Broker, `surebet/execution/pilot_authority.py` aj `surebet/server/phase_b_guard.py`
   musia byť z rovnakého vydania v `/opt/surebet-phase-b/current`. Bežný
   `provision-phase-b.sh` ani `surebet-release` túto inštaláciu nespravujú.
   **Pri zmene obsahu drop-inu** najprv over jeho zhodu s pôvodným vydaním, spusti `rollback --apply`
   z pôvodného vydania a až potom `install --apply` z nového. Neznámy súbor ani symlink nemaž a neprepisuj.
3. Až po diagnostike, samostatnom schválení zberu a overení všetkých STOP použi `start --apply`.
   Overí načítané väzby a odmietne dodatočné drop-iny oboch párov. Len tento príkaz po overení
   odstavenia uvoľní prípadný `failed` na exec páre. Spustí len exec socket. Broker si vyžiada
   socket čítača; ten spustí službu až pri prvej požiadavke.
   Socket vyžaduje aj dočasný odkaz `socket-start` na živý proces správcu v adresári guardu.
   Príkaz overí, že proces guardu aj schválenie ostali rovnaké. Obnova zberu sama socket
   nespúšťa. LIVE ostáva vypnuté.
4. Pred návratom staršieho brokera pri odstavenom zbere použi `rollback --apply`: zastaví a zamaskuje
   všetky štyri jednotky a odstráni vlastný drop-in. Starý neviazaný socket neobnovuj. Návrat do prevádzky
   vyžaduje opätovnú inštaláciu opravenej verzie a samostatný štart.

**Núdzový STOP pri súbežnej zmene:** najprv `stop --apply`. Na spoločný zámok `surebetctl` čaká najviac
30 s; ostatné akcie pri obsadení končia ihneď. Každé volanie `systemctl` má samostatný limit 30 s.
Pri nepotvrdenom STOP môžu jednotky stále bežať. Každá operácia má vlastnú značku
`/run/surebet-phase-b-exec-stop.pending.v1-*`. Prerušený štart, výmena jednotiek aj neúspešné
odstavenie blokujú ďalší štart cez CLI aj aktiváciu služby. Generácia `...exec-stop.generation`
sa pri overenom STOP atómovo zmení, preto starší čakajúci štart stratí platnosť. Po páde
zopakuj `stop --apply`: po overení oboch stavov
odstráni iba rozpoznané opustené požiadavky zachytené pred STOP. Súbežné požiadavky ostávajú chránené.
Starú značku `.pending`, neznámy súbor alebo symlink ponechá na kontrolu operátorovi. Blokujú štart,
odstavenie je naďalej možné. Zámok ani značky neodstraňuj ručne.

Ak treba priamo odstaviť jednotky, zachovaj rovnaký zámok aj pri núdzovom zásahu:

```bash
flock -w 30 /run/surebetctl.lock timeout 30s systemctl stop \
  surebet-phase-b-exec-broker.socket surebet-phase-b-exec-broker.service
```

Pri obsadení zámku sa príkaz nemusí vykonať. Ak odstavenie nevieš potvrdiť, eskaluj ho operátorovi.
Po skončení súbežnej zmeny zopakuj `stop --apply` na overenie oboch stavov. Neštartuj socket priamo.

## 4. On-demand Xvfb + SSH-tunelovaný VNC (manuálne prihlásenie / 2FA / CAPTCHA)

Automatické riešenie alebo obchádzanie CAPTCHA / 2FA je prísne zakázané. Keď operátor potrebuje manuálne prihlásenie, 2FA alebo CAPTCHA v izolovanom profile:

- **0 RAM v nečinnosti a bez startup race:** `surebet-phase-b-xvfb.service` má `StopWhenUnneeded=yes` a `ExecStartPost=.../phase-b-xvfb-run.sh --wait-ready --timeout 15` (čaká na UNIX socket `/tmp/.X11-unix/X99` aj atómicky zapísaný `phase-b.xauth` pred štartom VNC). Obe jednotky (`xvfb`, `vnc`) sú bez `[Install]` a s `Restart=no`. Po uplynutí `-timeout 300` (ak sa nikto nepripojí), stropu `RuntimeMaxSec=1800` alebo explicitnom `stop` sa zastaví `x11vnc` aj `Xvfb`.
- **Výhradne loopback + heslo + oprava macOS Screen Sharing:** `x11vnc` dostáva `-localhost -listen 127.0.0.1 -rfbport 5999 -rfbauth /var/lib/surebet-phase-b/vnc/phase-b.passwd -forever -shared -timeout 300` (`-forever -shared` opravuje okamžité odpojenie macOS Screen Sharing; súbor s heslom má práva `0600` vlastnený `surebet-exec`). `init-passwd` načítava heslo výhradne cez `--from-stdin` alebo `--from-file` (`0600`/`0400`, klasický RFB/VNC DES limit 8 znakov), odovzdáva ho do `x11vnc -storepasswd` výhradne cez PTY/stdin (nikdy cez CLI argument v `/proc/<pid>/cmdline`) a heslo nikdy nevypisuje do stdout ani stderr. Jednotka navyše v jadre vynucuje `IPAddressDeny=any` + `IPAddressAllow=localhost`. Nepočúva na LAN, WAN ani Tailscale a odmietne akúkoľvek inú adresu než `127.0.0.1`.

### Postup operátora (po budúcom nasadení na `proxmox2`)

1. **Jednorazová inicializácia hesla (na `proxmox2` ako `root`; heslo sa nikdy nevypisuje):**
   ```bash
   read -r -s -p "VNC heslo (RFB DES používa prvých 8 znakov): " VNC_PW; echo
   printf '%s\n' "$VNC_PW" | /opt/surebet-phase-b/bin/phase-b-vnc-helper.sh init-passwd --from-stdin
   unset VNC_PW
   ```
2. **Spustenie on-demand VNC (na `proxmox2` ako `root`):**
   ```bash
   /opt/surebet-phase-b/bin/phase-b-vnc-helper.sh start
   ```
3. **Otvorenie SSH tunela z MacBooku operátora:**
   ```bash
   ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 root@proxmox2
   ```
4. **Pripojenie VNC klienta na lokálny loopback:** `vnc://127.0.0.1:5999`, vykonanie manuálneho prihlásenia / 2FA / CAPTCHA a zatvorenie VNC klienta.
5. **Explicitné zastavenie (ak operátor nechce čakať na idle timeout):**
   ```bash
   /opt/surebet-phase-b/bin/phase-b-vnc-helper.sh stop
   ```

---

## 5. Prísne fail-closed `prefill_proxy` smerovanie (`AGENTS.md` §5.2)

- Každá zo 7 stávkových kancelárií (`fortuna`, `nike`, `tipos`, `synottip`, `stake`, `tipsport`, `monacobet`) má vlastný nezávislý záznam v `/etc/surebet-phase-b/proxy.json` (vlastník `surebet-exec:surebet-exec`, prísne práva `0600`; wildcard kľúče `default`/`_default` sú zakázané, vyžaduje sa autentifikácia aj verejná ne-loopback/ne-RFC1918 adresa).
- Aj keď `tipos` a `tipsport` môžu z rozhodnutia vlastníka zdieľať schválený proxy endpoint, v `proxy.json` majú samostatné položky a samostatné rozpočty.
- Vrstva `tools/prefill_proxy.py` poskytuje lokálny loopback-only relay na `127.0.0.1`, pridáva `Proxy-Authorization` preemptívne len na upstream hop a pri akomkoľvek výpadku alebo HTTP `407` vracia sanitizované `502` bez prechodu na `DIRECT`.
- Chromium/prehliadač v Phase B musí spúšťať s flagmi z `PHASE_B_CHROME_PROXY_FLAGS` (`--proxy-bypass-list=<-loopback>`, `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`, `--disable-quic`, `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`).
- **`phase-b-proxy-guard.sh` zlyhá fail-closed** pri každom z týchto stavov:
  - `SUREBET_PHASE_B_ALLOW_DIRECT != 0` alebo `PREFILL_PROXY_FAIL_CLOSED != 1`,
  - `PREFILL_PROXY_RELAY_HOST != 127.0.0.1`,
  - ne-loopback `NO_PROXY` alebo `HTTP_PROXY`/`HTTPS_PROXY` nastavené na `direct`,
  - chýbajúci, prázdny, symlinkovaný alebo príliš otvorený súbor (`!= 0600`/`0400`),
  - hodnota `direct`, `null`, prázdna URL, nepodporovaná schéma, neupravený `<redacted>` placeholder alebo duplicitné JSON kľúče.
- Prihlasovacie údaje proxy sa nikdy nevypisujú do stdout, stderr ani logov (`AGENTS.md` §13).

---

## 6. Master kill-switch (predvolene OFF) — priorita, arm a disarm

**Kompatibilita storna pred LIVE:** klienta aj exec brokera nasaď spolu pri vypnutom LIVE.
Nový broker odmietne LIVE `cancel_leg_online` od starého klienta bez `requested_at` a
`ticket_storno_deadline_at`. Starý broker tieto polia od nového klienta ignoruje, takže
nevynúti skorší termín tiketu. Pred povolením LIVE over rovnakú revíziu oboch procesov
aj po prípadnom návrate na predošlú verziu. Pri nezhode nechaj LIVE vypnuté.

### Pilot v2

Obsluha vyberá `pilot_policy/v2` oddelene od zapnutia LIVE. `PilotStore` pridá verziu
do `pilot_config` s predvolenou hodnotou `legacy_micro/v1` a trvalé `pilot_finance_v2_reservations`.
Pred migráciou odlož všetky databázy aj konfiguráciu podľa [postupu obnovy](../../tools/ops/recovery/README.md)
a [pravidiel BetTrackera](../../docs/redesign-bettracker-api.md#zálohy-pred-nasadením).
Pri návrate zachovaj všetky novšie doklady a generácie. Staršiu verziu nepúšťaj nad zmenenou
schémou bez overenia kompatibility. Pri otvorenej expozícii zastav návrat a zosúlaď stav.

- Pri nasadení a reštarte ostáva LIVE vypnuté. V overenom nasadení musí byť povolený aj
  prevádzkový režim procesu. Obsluha má jeden prepínač LIVE a samostatný HALT.
  V2 nepoužíva `live-armed`, USB ani jednorazový finančný súhlas. Nový pokus vyžaduje
  `MemAvailable ≥ 9 GiB`, CPU PSI `some avg10 < 35 %`, aktívny guard a žiadny STOP.
- `PHASE_B_PILOT_DB=unix:/run/surebet-phase-b-pilot-authorization.sock` je jediná produkčná
  adresa. Socket vytvorí systemd (`root:surebet-exec`, `0660`). Čítač pod `surebet-server`
  overí UID klienta a číta pôvodnú DB Inspectora iba na čítanie. Inspector pri produkčnom
  `--history-dir` aj čítač používajú `pilot_authority.STORE` v `inspector/pilot/`.
  Ak je iná cesta v nastavení alebo druhá DB či jej sidecary v `inspector/history/pilot/`,
  zastav nasadenie a over pôvod oboch stavov. Nič nepresúvaj. Pri rozpore Inspector
  zaznamená chybu a pokračuje bez API a dispečera pilota. Broker overí UID poslucháča,
  zhodu pokusu, plán, náklady a čas. Chyba čítača uzavrie podanie. Nezdieľaj adresár DB.
- Náklady: `/etc/surebet-phase-b/kill-switch/pilot-costs.json` vo vlastníctve roota,
  čitateľné brokerom, bez symlinkov. `pilot_cost_table/v2.entries` obsahuje po jednom
  `pilot_costs/v2` pre usporiadanú dvojicu a trh: revízia, zdroj, čas pozorovania a expirácie,
  výsledky a dve polia po 24 nezáporných celých nákladov v centoch pre vklady 1 až 24 €.
  Aj nulový náklad vyžaduje dôkaz. Neúplný, duplicitný alebo expirovaný záznam nestačí.
- Pred povolením vyžaduj rovnakú revíziu Inspectora, brokera a čítača, potvrdený doklad
  a nezávislé čítanie histórie oboch adaptérov, na prvej nohe aj potvrdenú konečnú vratku.
  Historické porovnanie `check_historical_receipt` potrebuje pôvodný doklad aj neskorší detail.
  Samo nepovoľuje LIVE. Prázdne `pilot_live_pairs` blokujú zapnutie.
- Po nasadení pri LIVE OFF skontroluj `automation`, rozhodnutie, skutočné prípravy oboch nôh,
  upratanie a nulový počet nových pokynov na podanie. [Kontrakt pilota](../../docs/SHARED_CONTRACTS.md#opakovaný-pilot).

### Staršia služba `surebet-phase-b-exec.service` – kontrola konfigurácie

1. **Predvolené hodnoty v `surebet-phase-b-exec.service`:** `PHASE_B_LIVE_EXECUTION=0`, `PHASE_B_EXECUTION_MODE=dry-run`, `SUREBET_PHASE_B_ALLOW_DIRECT=0`, `PREFILL_PROXY_FAIL_CLOSED=1`, `PHASE_B_MIN_MEM_AVAILABLE_GIB=9`.
2. **Konfiguračný súbor hostiteľa:** `EnvironmentFile=/etc/surebet-phase-b/phase-b.env` (`0600 root:root`, predvolene z `phase-b.env.example` tiež `PHASE_B_LIVE_EXECUTION=0`).
3. **Podmienka jednotky (`systemd`):** `ConditionPathExists=/etc/surebet-phase-b/kill-switch/live-armed` — bez súboru sa služba ani nespustí.
4. **Viacnásobná preflight kontrola (`ExecStartPre`):** `phase-b-proxy-guard.sh` + `phase-b-kill-switch-check.sh --mode=live`.

Pre povolenie `--mode=live` musia platiť **všetky 4 faktory súčasne**:

1. Presne `PHASE_B_LIVE_EXECUTION=1`; ak sú nastavené, aj `PHASE_B_EXECUTION_MODE=live` a `PHASE_B_KILL_SWITCH=0`.
2. Root-owned arm súbor `/etc/surebet-phase-b/kill-switch/live-armed` (`root:surebet-exec`, `0440` alebo `0640`, nie symlink, v adresári bez `o+w`) s povinným obsahom:
   ```ini
   PHASE_B_ARMED=1
   ARMED_BY=<operator>
   ARMED_REASON=<schvalenie-vlastnika>
   EXPIRES_AT_EPOCH=<unix-timestamp-v-buducnosti>
   ```
3. `MemAvailable ≥ 9 GiB` v `/proc/meminfo` bez zaokrúhľovania. Master kontrola odmietne aj nastavenie minima pod 9.
4. CPU PSI `some avg10 < 35 %` v `/proc/pressure/cpu`.

> `phase-b-exec-entrypoint.sh --preflight-only` vracia 0 len po úspechu oboch kontrol.
> Chybu brány prenesie volajúcemu. Pôvodný pevný návratový kód `20` patril staršej službe.
> Samostatný pilotný broker tento vstupný bod nepoužíva.

### Finančný preflight mikrorežimu (L6/L8a, výlučne offline)

Pre operátora a vývojárov: súhlas so zberom ani štart socketu neoprávňujú finančný pokus.
`pilot-broker/financial_preflight.py` nemá vydavateľa súhlasu, povolený pár ani trh.
Pri štarte s príznakom LIVE broker vyžaduje nezávislý lokálny zdroj revízie, plánu, poverenia,
rizika a overenia oboch trás. Zdroj zatiaľ chýba, preto zostáva podanie zatvorené aj po odistení
štartovacieho HALT. Kontrola `BrokerPreflight` viaže jediný pokus a opakuje `FinancialPreflight`
pri prijatí, príprave, stave READY a pred každým stiskom. Zlyhanie zablokuje ďalšie podanie.
Kontrola nevydáva poverenie, neozbrojí ovládač a nebráni ochrannému stornu ani čítaniu tiketu.

- `check(plan, one_shot_token=…, worst_loss_cents=…)` porovná nezávisle zostavený plán s aktuálnym
  súborom vlastníka `/etc/surebet-phase-b/kill-switch/financial-approval.json` (root, chránený adresár,
  samostatný súbor, rovnaké režimy ako arm). `financial_approval/v1` má presne polia `FinancialApproval`,
  vrátane celej revízie, poradia kanonických kľúčov, trhu s obdobím a čiarou, výberov, vkladov,
  limitov a odtlačku SHA-256. Platí `issued_at ≤ teraz < expires_at` a `revoked=false`.
  Tajomstvo ostáva mimo záznamov. Navonok iba kód `PreflightDenied.reason_code`.
- Strop je 100 centov na nohu, 200 spolu aj na najhoršiu stratu vrátane nákladov a denný limit.
  L5 musí pred akciou trvalo a atómovo spotrebovať ID aj odtlačok a preveriť dennú stratu.
  Odmietnutie, pád, vratka, polnoc ani ACK neobnovia pokus.
- Lokálne sondy musia zakaždým potvrdiť aktívny guard, neprítomnosť STOP/HALT a skutočnú zhodu
  trasy každého účtu s pridelenou proxy. Bez priamej náhrady. Vyžaduje sa master kontrola,
  kontrola zdrojov podľa nasadenej verzie `FinancialPreflight` a jednoznačné metriky.
  Prísnejšie kontroly WARM ostávajú samostatné. Zmena prostredia mimo procesu nepotvrdzuje STOP.

### Okamžité odzbrojenie (DISARM — emergency stop)

Pri pilote vyžaduj trvalý HALT a vypnutie režimov, nezávisle over STOP oboch párov jednotiek
postupom vyššie. Pri možnom podaní zachovaj expozíciu, over obe nohy a neopakuj akciu.
Tvrdý STOP platí aj pre storno. Pre staršiu službu vykonaj všetky kroky:

```bash
systemctl stop surebet-phase-b-exec.service surebet-phase-b-vnc.service surebet-phase-b-xvfb.service
rm -f /etc/surebet-phase-b/kill-switch/live-armed
# Overenie, že /etc/surebet-phase-b/phase-b.env má PHASE_B_LIVE_EXECUTION=0
```

---

## 7. Offline overenie (bez `root`, bez SSH, bez siete)

```bash
bash deploy/phase-b/verify-offline.sh
```

Alebo priamo pre konkrétny interpreter Pythonu (`3.11`, `3.13`, `3.14`, `3.15`):

```bash
python3.11 -m unittest discover -s deploy/phase-b -p 'test_*.py' -v
```

Testovacia sada overuje:
- syntax všetkých `.sh` skriptov (`bash -n`, a ak je dostupný `shellcheck`, spustí ho; ak chýba, presne to nahlási bez falošného pass),
- statické limity všetkých `systemd` jednotiek a šablón (`MemoryHigh=3584M`, `MemoryMax=4G`, prísny zákaz `CPUQuota=`, zachované `CPUWeight=10`, `IOWeight=10`, `Nice=10`, `MemorySwapMax=0`, `BindsTo=surebet-server-collection-guard.service`, izolácia `surebet-exec`, `127.0.0.1` VNC s `-forever -shared`, `PHASE_B_LIVE_EXECUTION=0`, nula tajomstiev),
- pozitívne aj negatívne behaviorálne testy pre `provision-phase-b.sh --dry-run`, `phase-b-proxy-guard.sh`, `phase-b-kill-switch-check.sh`, `phase-b-vnc-helper.sh --dry-run`, `phase-b-xvfb-run.sh --dry-run` a `phase-b-exec-entrypoint.sh`.

---

## 8. Rollback a úplné odstránenie z `proxmox2`

Postup sa nijako nedotýka bežiacich služieb `surebet-server*`, ich zberačov, guardu ani dát v `/var/lib/surebet-server`:

```bash
# 1. Zastaviť všetky Phase B jednotky (ak by niektorá bežala)
systemctl stop surebet-phase-b-exec.service surebet-phase-b-vnc.service surebet-phase-b-xvfb.service 2>/dev/null || true

# 2. Odstrániť Phase B systemd jednotky a slice po odstavení všetkých používateľov
rm -f /etc/systemd/system/surebet-phase-b.slice \
      /etc/systemd/system/surebet-phase-b-exec.service \
      /etc/systemd/system/surebet-phase-b-xvfb.service \
      /etc/systemd/system/surebet-phase-b-vnc.service
systemctl daemon-reload

# 3. (Voliteľne zazálohovať journal) a odstrániť izolované adresáre Phase B
rm -rf /run/surebet-phase-b /etc/surebet-phase-b /var/lib/surebet-phase-b /opt/surebet-phase-b

# 4. Odstrániť izolovaného používateľa a skupinu
userdel surebet-exec 2>/dev/null || true
groupdel surebet-exec 2>/dev/null || true
```

# Overenie proxy po nasadení

## Príčina a rozsah

Pri kontrole 25. 12. 2026 bežal Inspector a oba brokery Phase B na R46
(`225583d0cdd1`), kolektor MonacoBetSK na R41 (`66f4dd80e2f5`).
Revízie Phase B treba čítať v priestore pripojených súborov služby.
Inspector aj kolektor mali zhodný modul proxy a videli rovnaký súbor STOP.

Inspector posielal test aj overenie obnovy priamo z procesu so systemd
`IPAddressDeny=any`. Žiadna z troch kontrolovaných uložených trás nebola
vo výnimkách. Jadro hlásilo aktívny filter BPF pre vstup aj výstup služby.
Pri zahodení TCP spojenia vypršal päťsekundový limit ešte pred autentifikáciou.
Historické výsledky pokusov z formulára sa neukladali. Nie je možné určiť
priebeh každého neuloženého pokusu. Pôvodný HTTP test navyše používal
`OPTIONS *`, ktorý neoveroval schopnosť vytvoriť tunel.

MonacoBetSK mal uloženú HTTP proxy. Dôvodom existujúceho STOP bol HTTP 403.
Chýbajúci PySocks blokoval SOCKS5. V Chrome povoľoval editor, broker a zapisovač
novú trasu výhradne cez HTTPS.

## Postup správcu po schválení nasadenia

Príkazy sú určené pre správcu na serveri až po schválení nasadenia.
Pri neúspešnej kontrole nepokračovať. Premenné `BACKUP`, `RELEASE` a
`PROBE_PY` nastaviť na absolútne cesty k zálohe tejto zmeny, nemennej
revízii v `/opt/surebet-server/releases/` a interpreteru zo šablóny sondy.

1. Skontrolovať bežiaci guard, aktívne revízie a piny po službách.
   Počas údržby ponechať `PHASE_B_LIVE_EXECUTION=0` aj `live_enabled=0`.
   Pred reštartom zistiť z lokálneho `GET /api/arb` stav `running`
   a súkromne uložiť pôvodné `params.stake` a `params.min_profit`.
   Zálohovať chránenú konfiguráciu a tajomstvá spolu, vrátane súboru trás
   Phase B, STOP a histórie. Vytvoriť konzistentné SQLite zálohy databáz
   pilota aj EUR účtov. Nedávať ich do repozitára ani výpisov.
   Záloha musí zahŕňať aj naučený stav, pôvodné piny a drop-iny vrátane
   odstránenia novo pridaných súborov pri návrate. Pred prvou zmenou
   vyžadovať `rollback.py --check` s výsledkom `rc=0` pre každú zálohu.

   ```sh
   "${BACKUP:?}/rollback.py" --check || exit 1
   ```
2. Nainštalovať závislosti z `requirements.txt` vrátane `PySocks>=1.7.1`
   do skutočných prostredí Inspectora, sondy a kolektorov. Pre systémový
   Python služieb Phase B použiť balík `python3-socks` alebo spravované
   prostredie s PySocks. V každom interpreteri overiť `import socks`.
3. Nainštalovať `surebet-server-proxy-probe.socket` a
   `surebet-server-proxy-probe@.service` zo `systemd/`. Nastaviť `PYTHONPATH`
   a `ExecStart` šablóny na novú, čitateľnú revíziu a interpreter. Predvolenú
   cestu `current` použiť len ak naozaj odkazuje na túto revíziu.
   Pri samostatných vydaniach použiť drop-in. Pred zapnutím socketu
   vylúčiť `hidepid=2` (aj `hidepid=invisible`) a overiť prístup pod
   dynamickým účtom sondy v rovnakých obmedzeniach súborového systému.
   Pri chybe ponechať sondu vypnutú a ochrany nezoslabovať.

   ```sh
   pid=$(systemctl show -p MainPID --value surebet-server-inspector.service)
   test "$pid" -gt 0 || exit 1
   options=$(findmnt -no OPTIONS -T /proc) || exit 1
   case ",$options," in *,hidepid=2,*|*,hidepid=invisible,*) exit 1 ;; esac
   systemd-run --quiet --wait --pipe --collect -p DynamicUser=yes -p User=surebet-probe \
     -p ProtectSystem=strict -p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes \
     -p 'InaccessiblePaths=-/var/lib/surebet-server -/var/lib/surebet-phase-b -/etc/surebet-server -/etc/surebet-phase-b' \
     --setenv=PYTHONPATH="${RELEASE:?}" -- "${PROBE_PY:?}" -B -c '
   import sys, pathlib, socks, surebet.proxy_probe as probe
   root = pathlib.Path(sys.argv[1]).resolve()
   if pathlib.Path(probe.__file__).resolve() != root / "surebet/proxy_probe.py":
       sys.exit(1)
   if not pathlib.Path(sys.argv[2]).read_text().strip().endswith("/surebet-server-inspector.service"):
       sys.exit(1)
   ' "$RELEASE" "/proc/$pid/cgroup" || exit 1
   ```

   Do drop-inu `surebet-server-inspector.service` doplniť

   ```ini
   [Service]
   Environment=SUREBET_MONACOBET_STOP_FILE=/var/lib/surebet-server/monacobet/ACCESS-STOP
   Environment=SUREBET_PROXIES_FILE=/var/lib/surebet-server/inspector/history/proxies.json
   ```

   Overiť `runuser -u surebet-server -- test -r /var/lib/surebet-server/monacobet/ACCESS-STOP`.
   Existujúci STOP musí byť čitateľný aj v priestore Inspectora. Ak STOP
   neexistuje, overiť priechodnosť adresára cez `test -x`, marker nevytvárať.
   V `surebet-server-monacobet.service` musí `SUREBET_NATIVE_STOP_FILE`
   smerovať na ten istý STOP a `SUREBET_PROXIES_FILE` na zhodný súbor ako
   v Inspectore. Ak je uložená konfigurácia inde, zachovať jej cestu v oboch
   jednotkách. Skontrolovať aj `EnvironmentFile` a nadradený parameter
   Inspectora `--proxies-file`. Po reštarte porovnať iba tieto cesty z
   `/proc/<pid>/environ` oboch procesov bez výpisu prostredia. Zastavený
   kolektor kvôli kontrole nespúšťať, kontrolu procesu dokončiť pri
   schválenom štarte.

   Overiť jednotky cez `systemd-analyze
   verify`, vykonať `systemctl daemon-reload` a `systemctl enable --now
   surebet-server-proxy-probe.socket`. Inštancia vzniká pri požiadavke.
   Ponechať firewall Inspectora, prístup cez Unix socket kontroluje UID aj
   cgroup volajúceho. Sonda potrebuje DNS, systémové CA a spojenie s verejnou
   proxy. Nepotrebuje čítať prevádzkové dáta.
4. Nasadiť spolu Inspector, obidva operátorské formuláre, register, broker
   vykonávania, session broker, zapisovač trás, relé a skripty relácií.
   Skontrolovať aj `BindReadOnlyPaths` šablóny zapisovača. Aktualizovať
   dotknuté kolektory kvôli maskovaniu diagnostiky. Skripty VNC a relácií
   musia mať prístup k balíku `surebet` z rovnakého vydania ako broker.
   Postupne reštartovať iba dotknuté služby. Zachovať všetky STOP aj
   samostatné rozpočty. Nereštartovať
   guard. Nepovoľovať nové LIVE oprávnenia.

   Po každom reštarte porovnať SHA-256 všetkých nasadených súborov
   cez `/proc/<pid>/root` s kontrolným súčtom overeného balíka konkrétnej
   služby. Príklad pre Inspector používa manifest s relatívnymi cestami
   voči aktívnemu pinu. Pri bind mountoch použiť cesty viditeľné procesu.

   ```sh
   pid=$(systemctl show -p MainPID --value surebet-server-inspector.service)
   test "$pid" -gt 0 || exit 1
   (cd "/proc/$pid/root${RELEASE:?}" && sha256sum -c "${BACKUP:?}/inspector.sha256") || exit 1
   ```

   Ak vyhľadávanie pred reštartom bežalo, guard ho dovoľuje a teraz stojí,
   obnoviť ho cez `POST /api/arb/start`. Súbor `arb-params.json` v chránenej
   zálohe obsahuje iba pôvodný objekt s hodnotami `stake` a `min_profit`.
   Použiť skutočný lokálny port Inspectora, odpoveď nevypisovať.

   ```sh
   origin=http://127.0.0.1:8790
   curl -fsS -o /dev/null -H "Origin: $origin" -H 'Content-Type: application/json' \
     --data-binary "@${BACKUP:?}/arb-params.json" "$origin/api/arb/start" || exit 1
   curl -fsS "$origin/api/arb" | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["running"] is not True)' || exit 1
   ```

   Overiť pôvodné parametre a nové výsledky skenovania, príjem časovo
   označených pozorovaní aktívnych zdrojov a stav guardu.
5. Test vytvorí tunel cez proxy na pevný neutrálny cieľ `example.com:443`
   a overí cezň TLS certifikát cieľa. Na stávkovku neposiela požiadavku.
   Pri chybe sondy alebo odmietnutí tunela sa nepokúsi o priame spojenie.
   HTTPS overuje certifikát
   proxy; HTTP a SOCKS5 môžu preniesť prihlasovacie údaje bez šifrovania.
   Pri zmene trasy zadať oba údaje znova. Pre HTTP Basic používa kolektor
   kódovanie Latin-1 podľa `requests`, relé Chrome používa UTF-8. SOCKS5
   povoľuje pre každé pole najviac 255 bajtov UTF-8. Test kolektora nič neaktivuje.
   Pri nezmenenej zapnutej trase overiť po obnovení stránky posledný
   výsledok aj pri chybe. Test rozpracovanej trasy ho nesmie prepísať.
   Uloženie a reštart slotu Chrome môže otvoriť stávkovku, preto ho vykonať
   iba pri povolenom prístupe.
6. Obnovu MonacoBetSK potvrdiť iba ak je po vyriešení odmietnutia ďalší
   prístup povolený. Overuje sa uložená trasa a revízia STOP. Prijatie
   žiadosti ešte nepotvrdzuje úspešný zber. Schválenie platí najviac 60 sekúnd.
   Zmena spoločného súboru tajomstiev ho zneplatní aj pri úprave inej značky.
   Pri odkaze iba na premennú prostredia chýba overiteľná spoločná verzia;
   pred obnovou treba uložiť dvojicu cez formulár. Skontrolovať stav STOP a po
   povolenom spustení nové časové značky konkrétnych trhov v Gateway.

## Register a kompatibilita

Údaje pre relácie, proxy a SK pochádzajú z `INFO` jednotlivých balíkov
v `surebet/bookmakers/` cez `surebet/ingestion/registry.py`.
Modul `surebet/bookmaker_registry.py` poskytuje odvodené pohľady.
Pri zmene údajov obnoviť predvolené hodnoty pre staršie odpovede a audit
príkazom `python3 -m surebet.inspector.redesign.generate_session_books`.
Súlad so súborom `session_books.js` kontroluje `surebet.tests_sk_registry`.
`Synottip` sa zobrazuje ako SYNOTtip. Stake zostáva mimo zoznamu SK.
Nová značka bez osobitne schváleného adaptéra nedostane oprávnenie na LIVE.
Zobrazenie značky v registri nepotvrdzuje pripravenosť relácie ani dostupnosť účtu.

Pre aktuálnych sedem relácií netreba meniť zoznamy SQLite. Pri budúcom
rozšírení pridávať nové kľúče na koniec. Pilot a EUR V2 pri otvorení rozšíria
známu staršiu schému. Neznámu schému V2 treba preveriť samostatne. V1 používa
pôvodné kľúče. Staršia verzia V2 odmietne rozšírenú schému; pred návratom
po rozšírení treba zabezpečiť zachovanie nových účtovných záznamov.

## Návrat

Ponechať LIVE vypnuté. Skontrolovať zálohu a použiť jej skript na obnovu
pôvodného pinu aj drop-inov Inspectora. Po návrate Inspectora vypnúť
nový socket a overiť, že dobehli existujúce inštancie sondy.

```sh
"${BACKUP:?}/rollback.py" --check || exit 1
"$BACKUP/rollback.py" inspector || exit 1
systemctl disable --now surebet-server-proxy-probe.socket || exit 1
systemctl daemon-reload || exit 1
```

Ďalšie zmenené služby obnoviť po jednej vlastným overeným skriptom zo
zálohy danej služby. Ak staré relé nepodporuje uložený protokol, ponechať
slot zastavený a obnoviť zodpovedajúcu zálohu trás a tajomstiev. Zachovať
novšie STOP, históriu a naučené dáta. Zopakovať kontrolu SHA-256 s pôvodným
manifestom, kontrolu guardu a dátového toku aj podmienenú obnovu vyhľadávania.

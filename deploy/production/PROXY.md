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

1. Skontrolovať guard, aktívne revízie a odstávku údržby pri vypnutom LIVE.
   Zálohovať chránenú konfiguráciu a tajomstvá spolu, vrátane súboru trás
   Phase B, STOP a histórie. Nedávať ich do repozitára ani výpisov.
2. Nainštalovať závislosti z `requirements.txt` vrátane `PySocks>=1.7.1`
   do skutočných prostredí Inspectora, sondy a kolektorov. Pre systémový
   Python služieb Phase B použiť balík `python3-socks` alebo spravované
   prostredie s PySocks. V každom interpreteri overiť `import socks`.
3. Nainštalovať `surebet-server-proxy-probe.socket` a
   `surebet-server-proxy-probe@.service` zo `systemd/`. Nastaviť `PYTHONPATH`
   a `ExecStart` šablóny na novú, čitateľnú revíziu a interpreter. Predvolenú
   cestu `current` použiť len ak naozaj odkazuje na túto revíziu; pri
   samostatných vydaniach použiť drop-in. Overiť jednotky cez `systemd-analyze
   verify`, vykonať `systemctl daemon-reload` a `systemctl enable --now
   surebet-server-proxy-probe.socket`. Inštancia vzniká pri požiadavke.
   Ponechať firewall Inspectora, prístup cez Unix socket kontroluje UID aj
   cgroup volajúceho. Sonda potrebuje DNS, systémové CA a spojenie s verejnou
   proxy. Nepotrebuje čítať prevádzkové dáta.
4. Nasadiť spolu Inspector, obidva operátorské formuláre, register, broker
   vykonávania, session broker, zapisovač trás, relé a skripty relácií.
   Skontrolovať aj `BindReadOnlyPaths` šablóny zapisovača. Aktualizovať
   dotknuté kolektory kvôli maskovaniu diagnostiky. Reštartovať iba dotknuté
   služby postupne. Zachovať všetky STOP aj samostatné rozpočty. Nereštartovať
   guard. Nepovoľovať nové LIVE oprávnenia.
5. Test vytvorí tunel cez proxy na pevný neutrálny cieľ `example.com:443`
   a overí cezň TLS certifikát cieľa. Na stávkovku neposiela požiadavku. Pri chybe sondy alebo
   odmietnutí tunela sa nepokúsi o priame spojenie. HTTPS overuje certifikát
   proxy; HTTP a SOCKS5 môžu preniesť prihlasovacie údaje bez šifrovania.
   Pri zmene trasy zadať oba údaje znova. Test kolektora nič neaktivuje.
   Uloženie a reštart slotu Chrome môže otvoriť stávkovku, preto ho vykonať
   iba pri povolenom prístupe.
6. Obnovu MonacoBetSK potvrdiť iba ak je po vyriešení odmietnutia ďalší
   prístup povolený. Overuje sa uložená trasa a revízia STOP. Prijatie
   žiadosti ešte nepotvrdzuje úspešný zber. Skontrolovať stav STOP a po
   povolenom spustení nové časové značky konkrétnych trhov v Gateway.

**Návrat:** zastaviť údržbu, obnoviť predchádzajúce revízie a ich nastavenia
po službách. Ak staré relé nepodporuje uložený protokol, ponechať slot
zastavený a obnoviť zodpovedajúcu zálohu trás a tajomstiev. Po návrate
Inspectora vypnúť nový socket. Zachovať novšie STOP, históriu a naučené dáta.

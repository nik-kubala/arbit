# Kontrola zberačov (rozšírenie 1.20.0)

Prihlásený panel má odkaz **🧩 Zberače**, samostatná stránka `/scrapers`. Obnova každých 5 s.

Oddelené dôkazy:
- Rozšírenie posiela povolený stav každých približne 10 s; po 30 s bez hlásenia sa komunikácia nepovažuje za aktuálnu. To neznamená, že každý kurz je čerstvý.
- Pri každej stávkovke sa zobrazí príjem uložených odpovedí a vek poslednej odpovede. Údaje pochádzajú z ingest súborov, nie z PulseScore. Hranica Čerstvé je 120 s.
- Samostatne sa zobrazujú počty Chrome trhov a čerstvých zachytených Bet365 zápasov, ktoré scanner vyhodnotil; vidno aj prednosť PS a odmietnuté nezhody.
- Bet365 automat hlási aktívnosť, dôvod čakania/zastavenia, otvorenie vlastnej/vybranej karty, fázu, počty návštev a aktuálny verejný zápas. Navštívené nie je počet úspešne použitých kurzov. 0 cieľov znamená čakanie, nie dokázaný výpadok.

**Overiť prenos teraz** uloží jednorazovú výzvu s limitom 30 s. Existujúci tokenom chránený wanted polling ju doručí rozšíreniu; rozšírenie okamžite odpovie na `/api/extension-heartbeat`. Potvrdí sa iba nová odpoveď so správnou výzvou. Samotný HTTP POST z panela ani staré hlásenie test neukončia. Žiadne Bet365/PulseScore požiadavky ani Telegram správy navyše.

Nové serverové endpointy na čítanie a spustenie testu vyžadujú prihlásenú session; POST testu aj pôvodnú CSRF hlavičku. Heartbeat používa existujúci X-Ingest-Token. Stav sa atomicky ukladá do ignorovaných prevádzkových súborov `ingest/diagnostics/`. Ukladajú sa iba verzie, počty, časy, bezpečný druh chyby a verejné mená/ID zápasu. Tokeny, URL, cookies, obsah fronty a údaje účtu sa neprenášajú v tele ani sa nezobrazujú.

Pre živý stav je potrebné rozšírenie 1.20.0. Staršie rozšírenie môže stále posielať kurzy bez heartbeatov; stránka to rozlišuje. Po aktualizácii rozšírenia treba znova spustiť Bet365 automat alebo zvoliť existujúcu kartu. Ovládanie automatu zostáva v Chrome; serverová kontrola nemení jeho zapnutie.

Testy: autentifikácia a CSRF, whitelist bez tajných údajov, čerstvosť hlásenia, správna/nesprávna/nová/stará výzva a timeout, zachovanie zoznamu wanted, samostatné dôkazy príjmu kurzov, neplatné číselné údaje a lokálny heartbeat mock. UI JavaScript kontrolovaný syntakticky; živý test sa overuje po nasadení.

## Bet365 bez pripojeného ladenia (1.20.3)

Pozadie MV3 sa môže ukončiť a znovu spustiť. Automat preto obnovuje aktívnu reláciu zo session úložiska iba na pôvodnej karte a pôvodnej trase, so zapnutým zberom. Pred ďalšou navigáciou musí prísť čerstvý plán. Ručný Stop, výzva na overenie, zmenená alebo zatvorená karta sa automaticky nereštartujú. Po úplnom reštarte prehliadača bez session stavu treba zber spustiť ručne.

Budík Chrome každých 30 sekúnd načíta plán vlastného servera a odošle heartbeat; nevykonáva požiadavky na stávkovky. Pri skrytej karte sa zber pozastaví. Okno Bet365 musí zostať otvorené a neminimalizované.

V popupe je **Diagnostika Bet365**: posledných 20 z najviac 80 uložených zmien stavu s časom, dôvodom, fázou a verejným ID zápasu. Neobsahuje tokeny, URL, cookies, účet ani DOM. Denník je lokálny v rozšírení a prežije uspanie pozadia.

Reálny overovací beh musí prebehnúť so zatvoreným popupom a bez pripojeného ladenia Bet365. Kontroluje sa rast počtu prijatých odpovedí aj použitých trhov; úspešný heartbeat sám nestačí.

## Výpadok plánu a jeden reload (1.20.4)

Pri čakaní na čerstvý plán servera (napr. ~2 min oneskorenie scannera 9. 11.) sa 20 s limit načítania stránky pozastaví a po návrate plánu začína odznova. Predtým čakanie limit „zožralo“ a hneď po návrate plánu prišiel falošný STOP „Detail sa nenačítal“.

Keď sa detail do 20 s nenačíta (žiadna čitateľná odpoveď stránky), automat raz skúsi stránku znova načítať. Až druhé zlyhanie na tej istej sekcii zastaví automat („ani po opakovanom načítaní“). Blokácia/overenie zastavuje hneď ako predtým, bez retry.

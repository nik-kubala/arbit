# PREMATCH – noc 6. 12. 2026 (CET)

**Priebežný záznam, nie výsledok celej noci.** Prvá úplná vzorka o 01:41:44: 2 zo 6 zdrojov dodávali dáta. Scanner uviedol `fortuna` a `tipos`; Inspector prijímal oba PREMATCH streamy. Všetky hodnoty sú z agregátov; žiadne trasy s povereniami, hlavičky či odpovede stránok sa neukladajú.

| Zdroj | Stav | Merané req/s | Strop req/s | Úspech vo vzorke | Zápasy / trhy / výbery | Klasifikované trhy | Vek trhov p50 / p95 | Expirované |
|---|---|---:|---:|---|---|---:|---|---:|
| Fortuna | healthy, direct | 5,271 | 20 | 99,95 % (n=1 853) | 1 962 / 136 454 / 320 847 | 47 901 | 213 / 840 s | 60 784 |
| Tipos | healthy, vlastná proxy | 0,349 | 10 | 100 % (n=79) | 1 864 / 131 074 / 570 507 | 75 758 | 171 / 210 s | 0 |
| Tipsport | disabled | — | 10 | — | — | — | — | — |
| Niké | disabled | — | 20 | — | — | — | — | — |
| SYNOTtip | disabled | — | 10 | — | — | — | — | — |
| Stake | disabled | — | 10 | — | — | — | — | — |

Horizonty regulátorov sa líšia. Pomlčka znamená chýbajúce aktívne meranie, nie 0 úspešnosť. Percentily trhu sú odhady z histogramu Inspectora. Čísla príjmu, klasifikácie a veku pochádzajú z rôznych okamihov posledného hlásenia. Veľký počet expirovaných trhov Fortuny nie je dôvod na predĺženie publikačných lehôt.

CPU PSI some/full avg10 = 0,08/0,00 %, pamäťové PSI = 0,00/0,00 %, MemAvailable 21 266 328 KiB. CPU % / RAM MiB: guard 0/6,1; Fortuna 38,9/664,1; Tipos 34,1/709,1; Gateway 0,1/21,1; Scanner 100,2/1 914,0; Inspector 81,5/1 546,0; systémový monitor 0,3/14,9. Žiadny detegovaný proces Chrome, bez hlásiacich automatov. Veľkosť fronty preto nebola zmeraná.

Druhá úplná vzorka po 300,000 s: Fortuna 5,448 req/s, 3 567 úspechov z 3 569, vek p50/p95 243/497 s, 41 830 expirovaných trhov; Tipos 0,250 req/s, 132/132, vek 123/151 s, žiadny expirovaný trh. Ostatné štyri zdroje zostali vypnuté. Guard PID 1862372 bez reštartu; CPU aj pamäťové PSI some/full 0,00 %, MemAvailable 21 263 964 KiB.

**Prečo sa nespustili ďalšie zdroje:** v lokálnom Chrome teste pri otvorenej bráne prišlo na server 20 HTTP požiadaviek na 20 povolení. Pri zatvorenej bráne neprišla žiadna z 18 posudzovaných HTTP požiadaviek, **prišiel však jeden WebSocket Upgrade bez povolenia**. Neskoršie počítanie rámcov nenahrádza povolenie handshake. Prvý prenos zdieľaného workera nie je garantovane zadržaný; service worker nebol v tomto teste pokrytý. Test preto vrátil kód 1. Niké, SYNOTtip a Stake nemajú povolenú produkčnú aktiváciu na základe tohto výsledku. Pri Tipsporte je explicitná priama trasa overená iba proti localhostu; podľa pravidiel projektu sa automatizovaný Chrome proti skutočnému Tipsportu nespúšťa. Historický 429 nie je nové HTTP meranie.

## Záznam nezávislý od OMP

Na `proxmox2` beží `surebet-night-observations-20261206.service`. Každých ~300 s číta iba slučku `127.0.0.1:8790/api/ops`, lokálne stavové súbory a `/proc`; aktívne zdroje nekontaktuje. Jednotka má prístup do siete iba na loopback. Riadky zostanú v `/var/lib/surebet-night-observations-20261206/samples.jsonl`. Koniec je nastavený na 08:00 CET, nezávisle od SSH a OMP; prechodná jednotka neprežije reštart hostiteľa. Neúplný odber sa zaznamená ako `sample_error`, nie ako nulová prevádzka. Prvý pokus pod dynamickým UID nemohol čítať súkromné stavové súbory; tá jednotka bola zastavená, práva súborov zberačov neboli zmenené. STOP/reštarty medzi vzorkami treba overiť v pôvodnom journale guardu.

Pre čítanie (bez štartu zberu):

```sh
ssh proxmox2 systemctl status --no-pager surebet-night-observations-20261206.service
ssh proxmox2 cat /var/lib/surebet-night-observations-20261206/samples.jsonl
ssh proxmox2 journalctl -u surebet-server-collection-guard.service --since '2026-12-06 01:40:00' --no-pager
```

Sledovanie nič neopravuje ani nereštartuje. Pri probléme zastaviť iba meranie: `ssh proxmox2 systemctl stop surebet-night-observations-20261206.service`. Záloha pred archiváciou starého incidentu Tipsport: `/root/surebet-tipsport-incident-2l0qtc96/`; neprepisovať novšie odmietnutie ani konfiguráciu iných zdrojov.

## Ranná prevádzka po skončení nočného merania

- **Tipos, 09:59 CET:** po zastavení jeho jedinej jednotky sa zmenil iba uložený `rates.tipos.prematch.ceiling` z 1 na 10 req/s. Aktuálne tempo 0,75/s, história regulátora a pôvodná proxy ostali zachované. V produkcii o 10:26 CET: 429 úspešných odpovedí zo 429 požiadaviek od reštartu, 0,261 req/s v okne regulátora, 1 926 zápasov / 132 475 trhov / 578 023 výberov, vek trhov p50/p95 117/142 s. Číslo 429 tu označuje **počet** odpovedí, nie HTTP stav. Strop 10/s nie je požadované prevádzkové tempo.
- **Tipsport, 10:25:56 CET:** priama anonymná požiadavka `POST /rest/offer/v2/offer` dostala novú výzvu. `automat@prematch` na `a23781615902` zastavil zdroj po prvej požiadavke a Gateway uložila stav `challenge`. Bez `Retry-After`, bez zmeny trasy, bez zásahu do novembrového archívu. O 10:30:46 CET automat stále vykazoval presne **jednu** požiadavku. Žiadny úspešný produkčný v2/v3/detail ani kurz v Scanneri/Inspectore. Lokálny replay nie je produkčný výsledok.
- **Dopoludňajšie meranie 10:50 CET:** prijatý PREMATCH a exportované kurzy v Scanneri pre päť zdrojov: Fortuna 133 145, Tipos 223 863, Niké 33 164, SYNOTtip 145 656 a Stake 1 230. Tipsport ostal na novej výzve s 0 kurzami. Merané tempo bolo v rovnakom poradí 6,897 / 0,215 / 7,017 / 0,242 / 1,000 req/s; ide o rozdiely počítadiel, nie stropy. Guard od nočného merania nezmenil PID. Úplná tabuľka, verzie, metodika, čerstvosť a postup návratu: `surebet-scanner/docs/remote-server-deployment.md`, časť **Obnova PREMATCH a stropy, 6. 12. 2026**.

## 8. 12. 2026 – koordinovaná výmena šiestich zdrojov

Po prvom nasadení posielalo dáta všetkých šesť. Po poslednej oprave telemetrie Stake ostalo **päť zberačov v prevádzke**, SYNOTtip zastavil nový HTTP 302 hlavného dokumentu o 01:31:47 CET (`denied/2`, nie limit 401). Neobnovovať ho automaticky. V záverečnom okne 01:35:53–02:38:48 mal guard rovnaký PID a súhlas vo všetkých 14 meraniach; žiadny zahodený upload. Najslabšia čerstvosť aktívnych zdrojov: Tipsport 39,0 % a Stake 55,3 % otvorených trhov do 300 s. Generácia Stake 3 prežila reštart, 1 zostala odvolaná.

[Tabuľky za 62,9 min a metodika](../../surebet-scanner-evidence/integration-20261208/REPORT.md) · [revízie, handoffy a presná revalidácia](../../surebet-scanner-evidence/integration-20261208/INTEGRACIA.md) · [návrat konkrétnych služieb bez obnovy starých grantov](../../surebet-scanner-evidence/integration-20261208/ROLLBACK.md).

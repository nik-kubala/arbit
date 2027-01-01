# Stake – správa o overení integrácie

27. 12. 2026 · [`stake`](../../../surebet/bookmakers/stake/) · `surebet-odds/1`

## Rozsah a vstupy

Jediným meraným vstupom bola syntetická vzorka PREMATCH v tvare GraphQL. Umožňuje preveriť mechaniku exportu.
Podávanie reálnych stávok cez Stake je trvalo zakázané.

## Spôsob objavovania

Spôsob objavovania turnajov vychádza z `stake.mjs`; meranie používa lokálny `CaptureSource` s pevnými
hodinami. Skutočná stránka ani jej odpovede sa neoverovali.

## Spustené overenia

Python 3.13, izolovaný pracovný adresár, `PYTHONPATH` nastavený na koreň repozitára.

- `python -m surebet.ingestion evidence stake`: úspech (kód 0), [tabuľka výsledkov](COVERAGE.md).
- `check_integration.py stake`: kód 0 vrátane Inspectora E2E, 1 riadok dôkazov pre Stake.
  `check_integration.py --all` v izolovanom behu: `TOTAL 10/10 passed`, kód 0. Pred opravou 9/10;
  adaptér čítal prostredie priamo. Skoršie výpadky pri súbehu kontrol spôsobila samostatná
  kolízia na pevnom porte príjmu Inspectora (`EADDRINUSE`).
- `python -m surebet.bookmakers.stake.tests`: `Stake adaptér: OK – 63 testov`, kód 0 na Pythone 3.11, 3.13 a 3.15.
  Nový test overuje, že relatívna cesta nepovolí kooperatívne potvrdenia.
- `python -m unittest surebet.coop.tests surebet.coop.tests_pair surebet.coop.tests_remediation`:
  `OK` (84 testov), `python -m surebet.ingestion.tests`: `OK – 73 scenárov offline`, oba kód 0.
- `node --test tools/bet365-cdp/test-coop-permit.mjs`: 32/32, kód 0. Izolované
  `python -m surebet.main --demo --once --profile-scan`: 1 zápas, 0 nových správ, kód 0.
- Parita s `df07ced7`: pri pevných hodinách a zjednotení náhodných epoch sa zhodovali všetky polia
  7 syntetických zápasov, 28 trhov a 64 výberov. Obe cesty cez register zachovali aj identitu súťaží
  a poradie výberov. Zhodovali sa všetky tri dávky (snímka, delta, vynútená snímka).

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | Natívny tvar dát dodáva zberač v Chrome. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Spojenie s GraphQL ani aktuálna schéma sa netestovali. |
| Offline implementačná správnosť | OVERENÉ | Syntetická vzorka, prenos kontraktu a lokálny Inspector. |
| Reálny PREMATCH zber | NEOVERENÉ | Chýba porovnanie s reálnym katalógom a časmi cien. |
| Reálny LIVE zber | NEPOUŽITÉ | Balík deklaruje `INFO.live=False`; in-play nie je súčasťou zberu. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Chýba nezávislé porovnanie s ponukou v rovnakom čase. |
| Zostávajúce neoverené správanie | — | Porovnať skupiny a špecifikátory medzi stránkou turnaja a detailom. |

## Kompatibilita s inšpektorom kurzov

Východiskový výsledok `check_inspector.py stake`: **OK (kontrakt + Inspector E2E)**. Overený bol PREMATCH;
in-play zdroj balík nedeklaruje.

- Kontrakt: prenos ID, názvov, `extra`, trhov aj výberov cez `/odds/v1`; neklasifikované trhy ostali mimo exportu do arbitráže. Duplicita a staršia dávka sa ignorovali, po strate dávky bola potrebná snímka.
- Lokálny E2E: karta `Stake`, rodina `Stake`, strom a detail. Simulované zmeny cien, pozastavenie, obnovenie, zmena definície, expirácia a odstránenie sa overovali oddelene.
- Test zahŕňal aj nepoužiteľný zdroj, sériu zmien, výpadok a reštarty. História ostala oddelená a zachovala sa po reštarte; Inspector nenadviazal externé spojenie. Prevádzkové počty `Coverage` ani správanie webu tým overené nie sú.

## Neoverené predpoklady

Význam šablón treba doložiť pravidlami Stake vrátane predĺženia a vrátenia vkladu. Syntetická vzorka
nepreukazuje stabilitu ID pri zmene času zápasu.

## Obmedzenia a zostávajúca práca

Pri úpravách spustiť testy balíka vrátane `test_valid_arbitrage_and_false_lookalikes` a
`test_stale_detail_cannot_resurrect_a_removed_fixture`. Kontrolu integrácie možno zopakovať z dočasného
adresára:

```sh
python "$PYTHONPATH/.opencode/skills/bookmaker-integration/scripts/check_integration.py" stake --root "$PYTHONPATH"
```

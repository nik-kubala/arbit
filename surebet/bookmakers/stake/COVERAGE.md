# Stake – pokrytie PREMATCH

## Zhrnutie

Meranie nižšie je syntetická skúška spracovania, nie odhad ponuky Stake. Neznámy trh zostane v kontrakte; chýbajúca sémantika ho vylúči z výpočtu, nie zo zberu.

## Overené športy, súťaže, zápasy a trhy

| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |
|---|---|---|---|---|---|---|---|---|
| prematch.json (zberač stake.mjs native=true, syntetické) | 7 (0) | 4 | 5 | 28 | 22 | 64 (61) | 24 (21) | 6 / 23 / 52 |

### prematch.json (zberač stake.mjs native=true, syntetické)

- Športy (natívny → scanner): `ice-hockey` → icehockey, `soccer` → soccer, `tennis` → tennis, `volleyball` → volleyball
- Kľúče trhov v arbitráži: `h2h` 6, `ah` 2, `set1_h2h` 2, `totals` 2, `1h_h2h` 1, `1h_totals` 1, `away_totals` 1, `btts` 1, `dc` 1, `dnb` 1, `h2h_regtime` 1, `home_totals` 1, `pts_totals` 1, `sets_ah` 1, `sets_totals` 1
- Vyradené zápasy: `no_engine_markets` 1
- Vyradené trhy: `unclassified` 4, `market_suspended` 1
- Trhy bez sémantiky: 4 typov; najčastejšie (typ, počet, príklad – dôvod): `1` 1× (1x2 – neznámy špecifikátor – varianta trhu nie je doložená: exactorder), `16` 1× (Handicap {hcp} – celá čiara (push) nemá settlement dôkaz), `202` 1× ({!setnr} Set - Winner – špecifikátory nezodpovedajú doloženému tvaru trhu), `9` 1× (Exact total goals – šablóna trhu nie je doložená v legacy providerovi)
- Zápasy len s čiastočným zoznamom trhov: 7

## Dôkazy úplnosti

Počet prijatých zápasov nie je deklarovaný počet. `tournament.fixtureCount` slúži len pre príslušný turnaj. Samotné plné stránky, krátky detail, chýbajúci počet alebo chýbajúca stránka nepreukazujú odstránenie. Celosvetová ponuka ani počet všetkých trhov zápasu nemajú nezávislý menovateľ; `complete=False`.

## Dostupné verzus zbierané

Cieľ: všetky prijaté skupiny, šablóny, trhy a výsledky vrátane neznámych a pozastavených. SRL/simulácie sú výslovná výnimka. Kontrakt rozlišuje natívny stav, existenciu ceny, klasifikáciu a jej použiteľnosť. Stropy dotazu, nerozpoznané športy a neúplné odpovede obmedzujú reálne pokrytie.

## PREMATCH a LIVE

Len PREMATCH. Aktivita WebSocketu stránky je meranie prenosu, nie kurzový zdroj. Začiatok zápasu alebo prechod do LIVE ukončí prematch ponuku.

## Čerstvosť a obnova

Čas trhu sa viaže na začiatok konkrétnej úspešnej požiadavky. Novšia hlavička ho neposunie. Rýchly detail je aditívny; staršia odpoveď neprepíše novší trh ani neobnoví odstránený zápas. Kandidátske TTL `unified_300s` nie je limit na publikovanie. Frekvenciu živých potvrdení tento test nemeria.

## Sémantika trhov

`mapping.RULES` vychádza z doložených natívnych šablón starého adaptéra. Identitu určuje inštancia trhu, šablóna, jej presné špecifikátory a roly pôvodných výsledkov. Chýbajúce identifikátory, celé a štvrťové čiary, neznámy variant či konfliktné ceny nie sú oprávnené na výpočet. Hockey regulation/OT a jednotky sety/body ostávajú odlišné. Nejde o schválenie settlementu Stake.

## Neznáme, medzery a nepodporované

Oficiálny herný plán Stake v podkladoch chýba. Review Queue/XLSX uchováva návrhy, settlement na neoverené pravidlá naďalej upozorňuje. Nie je doložený výber jednej selekcie na serveri, verejné natívne HTTP bez kontextu stránky, SDK tiketu ani úplnosť inventára.

## Ako meranie zopakovať

`python -m surebet.ingestion evidence stake` a `python -m surebet.bookmakers.stake.tests` v izolovanom pracovnom strome bez prevádzkovej konfigurácie.

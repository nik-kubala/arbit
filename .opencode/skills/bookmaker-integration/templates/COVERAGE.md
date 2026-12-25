# {{BOOKMAKER}} – pokrytie

<!-- Šablóna. Čísla sem patria len namerané: z `python -m surebet.ingestion evidence {{KEY}}` (záznamy)
     alebo z ingest_status.json skutočného behu (uveď dátum, trvanie, nastavenie). Odhad nie je dôkaz.
     Nadpisy `##` nemeň – kontroluje ich scripts/check_integration.py. -->

Posledné meranie: {{DÁTUM}} · zdroj čísel: {{záznamy vo fixtures | živý beh N min}}

## Zhrnutie

<!-- 3–6 viet: čo je dokázané, čo je len na záznamoch, čo nie je overené vôbec. Slovo „úplné“ použi iba
     tam, kde je deklarovaný rozsah stávkovky porovnaný so zozbieraným. -->

## Overené športy, súťaže, zápasy a trhy

<!-- Vlož tabuľku a detaily z `python -m surebet.ingestion evidence {{KEY}}` bez ručných úprav čísel.
     Riadky tabuľky začínajúce `| ` sú záväzné: check_integration.py ich porovná s čerstvým behom.
     Sekcie `### <záznam>` sú informatívne – vlož ich tak, ako ich príkaz vypísal, neprepisuj čísla. -->

## Dôkazy úplnosti

<!-- Samostatne PREMATCH/LIVE: deklarované počty stávkovky vs. zozbierané športy, súťaže, zápasy,
     trhy, výbery a ceny (ak menovateľ chýba, NEOVERENÉ); dátum, trvanie a konfigurácia reálneho behu.
     Automatická enumerácia od katalógu, stránkovanie do konca, nové/zrušené udalosti,
     porovnanie s nezávislým zdrojom. Pre každý krok dôkaz alebo NEOVERENÉ.
     Úplnosť záznamu ani otvorených kariet nie je úplnosť ponuky; meranie platí iba pre uvedený rozsah. -->

## Dostupné verzus zbierané

<!-- Rozdiely: čo stávkovka ponúka a adaptér nezbiera (športy, typy zápasov, trhy, varianty) a prečo.
     Patria sem filtre, capy, zakázané/nedostupné cesty a ručne otvorené pohľady (Coverage.gaps).
     Uveď natívny alebo schválený browser-dependent režim; tento verdikt nie je dôkaz úplnosti. -->

## PREMATCH a LIVE

<!-- Zvlášť pre každý režim: automaticky objavuje a zbiera? odkiaľ? čo je overené záznamom,
     čo reálnym behom? Dôkazy cien a ich zmien, nie iba HTTP úspech, handshake či subscription ACK. -->

## Čerstvosť a obnova

<!-- Namerané intervaly obnovy (nie vek poslednej snímky), max_age, správanie pri výpadku, medzere,
     duplicite, novom spojení – s odkazom na test, ktorý to dokazuje. -->

## Sémantika trhov

<!-- Klasifikované typy (počet, zoznam) s dôkazom; neklasifikované typy (počet, najčastejšie) a čo by
     bolo treba na ich overenie. Trhy bez sémantiky sa zbierajú, ale neporovnávajú. -->

## Neznáme, medzery a nepodporované

<!-- Otvorené otázky, neoverené predpoklady, čo treba zmerať naživo. -->

## Ako meranie zopakovať

<!-- Presné príkazy. -->

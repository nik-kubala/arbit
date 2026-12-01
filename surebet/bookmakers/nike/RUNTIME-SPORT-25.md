# Niké: biatlon v novšej prevádzkovej snímke

Prvá vzorka baseline 1. 12. 2026: 25 natívnych športov, 1 060 zápasov a 49 972 trhov.
Starší inventár mal 24 športov, 1 055 zápasov a 21 263 trhov; počty sú z inej snímky
a nedokazujú zmenu pokrytia.

Identifikácia z `classification-production-before.jsonl` (baseline riadok 1): šport 59,
3 zápasy / 33 trhov / 75 výberov, typy 368/254/255/2582/3782/3816/3817. Slug `/biatlon`
nie je v `SPORTS` a žiadne pravidlo typy nepokrýva.
- Všetky trhy športu 59 idú ako `semantics=None` + note „natívny typ pre tento šport nemá
  overený význam“; zbierajú sa, ale bez sémantiky (fail-closed).
- Engine: „šport None nemá pravidlá trhov“ — žiadny kanonický kľúč ani účasť v arbitráži.
- Loopback replay 19:38 (post-review mapper) to potvrdil zmeraním: 36 natívnych stávok športu 59,
  0 klasifikovaných, poznámka „natívny typ pre tento šport nemá overený význam“; per-trh stavy/ceny
  v `replay-loopback-audit.json` (typy 59|*, `sport: null`).

Trhy vrátane cien zostávajú v kontrakte. Mapovanie by vyžadovalo pravidlá a podporu jednotiek a formátov.

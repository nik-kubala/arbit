# Offline overenie rozhodnutí agenta

Syntetické úlohy pre vývojárov a agentov. Python 3.11+, iba štandardná knižnica.
Skript nevolá model, sieť ani históriu. Model vyberá postup; jeho odpoveď sa nikdy nespúšťa.

Z koreňa repozitára:

```bash
e=evals/offline_verification
python3 -B "$e/score.py" dev --prompt
python3 -B "$e/score.py" dev < /cesta/mimo/repozitara/odpovede.json
```

`--prompt` vypíše zadanie bez kľúča. Čerstvému agentovi daj len zadanie a hodnotené
pokyny. Vráti jeden JSON objekt s ID a písmenami, napr. `{"priklad":"B"}`. Do vstupu
patria iba tieto voľby. Každý prípad má jeden bod, bez čiastočných bodov. Kód návratu:
**0** všetko správne, **1** chyba v rozhodnutí (vypíše ID a vysvetlenie),
**2** neplatný vstup alebo sada. Duplicitné, chýbajúce aj nadbytočné ID zneplatnia beh.

## Porovnanie

1. Zafixuj `cases.json`, verziu modelu, nastavenia a počet opakovaní. Zachovaj rovnaké
   zadanie, nástroje a bezpečnostné obmedzenia. Meň iba skúmané pokyny.
2. Spusti samostatne `dev` (diagnostika), `sandbox` (voľba adresárov) a `holdout`
   (kontrolné obmeny). Pre každú sadu a opakovanie použi čistý kontext bez prístupu
   ku kľúču či minulým odpovediam. Podľa `holdout` nedolaďuj pokyny.
3. Uveď aj chyby, neplatné a chýbajúce behy. Rovnaké plné skóre nedokladá zlepšenie.
   Výber odpovede nepreukazuje, že agent konkrétny test vykonal.

Nový prípad v `cases.json` potrebuje jedinečné ID v sade, `question`, aspoň dve
`options`, správne písmeno `answer` a zdôvodnenie `why`. Používaj iba syntetické dáta.
Pri zmene volieb `sandbox` aktualizuj aj ich väzbu na pokusy v `test_score.py`.

Testy hodnotenia a lokálne pokusy s exportom, `unittest` a macOS `AF_UNIX`:

```bash
python3 -B -m unittest discover -s evals/offline_verification -v
```

Pokusy používajú vlastné dočasné adresáre; test limitu soketu sa mimo macOS preskočí.
Pri reprodukcii exportu porovnávaj fyzické cesty (`pwd -P`). Na Macu môžu `/tmp`
a `/private/tmp` označovať rovnaké miesto a textové porovnanie môže prekryť chybu.
Pre samotný projekt pozri [offline-verification](../../.opencode/skills/offline-verification/SKILL.md).

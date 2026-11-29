# Odds Inspector: lokálny diagnostický lab

Jeden Inspector číta iba lokálne exporty `surebet-odds/1`. Zberače bežia v samostatných procesoch zo svojich worktree; nie je potrebný merge. Lab nenačítava produkčnú `.env`, nespúšťa scanner a nepoužíva PulseScore ani Telegram.

## Spustenie a zastavenie

```bash
cd /Users/nkubala/.local/share/opencode/worktree/e44edc/feat/odds-inspector-lab
PY=../bookmaker-ingestion/venv/bin/python
"$PY" -B tools/odds_lab.py offline
```

Otvor [offline panel](http://127.0.0.1:8890). Hlavička **OFFLINE REPLAY – NIE AKTUÁLNE KURZY** ostáva vo všetkých pohľadoch. Časy nahrávok sa posúvajú kvôli lokálnej kontrole čerstvosti; nie sú časom aktuálnej ponuky. Pokrytie skutočnej ponuky je neznáme. Klikni na stávkovku, vyber PREMATCH alebo LIVE. V detaile sú aj trhy bez sémantiky; pri Bet365 LIVE `204630463` má história dva zachytené cenové pohyby.

V samostatných termináloch môžeš namiesto spoločného príkazu spustiť len vybrané procesy. V každom zopakuj `cd` a `PY` zhora:

```bash
"$PY" -B tools/odds_lab.py offline nike       # alebo bet365, tipos, fortuna, doxxbet, synottip, chance
"$PY" -B tools/odds_lab.py offline inspector   # pripojí sa na už bežiace exporty
```

Obsadený port zastaví štart pred spustením detí. Pri výpadku jedného exportu Inspector ponechá históriu a vyradí nedôveryhodné ceny. Samostatný zberač možno znovu spustiť na jeho porte bez reštartu panela. `Ctrl+C` ukončí len procesy daného príkazu. Pri zastavení z iného terminálu nastav `LAB_PID` na číslo **Dohľad PID** vypísané tým štartom a použi `kill -TERM "$LAB_PID"`. Nepoužívaj hromadné ukončenie Python procesov.

| Proces | Offline | Real |
|---|---:|---:|
| Bet365 | 8871 | 8771 – pasívny export |
| TIPOS | 8872 | 8772 |
| Fortuna | 8873 | 8773 |
| DOXXbet | 8874 | 8774 – rezervovaný, bez pripojenia |
| Niké | 8875 | 8775 |
| SynotTip | 8876 | 8776 – iba LIVE sonda |
| Chance SK | 8877 | 8777 – pasívny export |
| Odds Inspector | 8890 | 8790 |

Každý štart vypíše nový adresár `odds-<režim>-…` a PID/log každého procesu. História je v `inspector/history/`, po jednej SQLite databáze na stávkovku. Nový Inspector začína s novou históriou; predchádzajúce súbory sa neprepisujú. Prázdny export ani dostupný HTTP port nie sú dôkazom použiteľných cien.

## Diagnostika

```bash
BASE=http://127.0.0.1:8890                     # pre real: http://127.0.0.1:8790
curl -fsS "$BASE/api/books" | "$PY" -m json.tool
curl -fsS "$BASE/api/diag?bk=FortunaSK" | "$PY" -m json.tool
curl -fsS http://127.0.0.1:8873/odds/v1/sources  # pre real Fortuna: 8773
curl -fsS "$BASE/api/arb" | "$PY" -m json.tool
```

V `/api/diag` alebo na karte **Diagnostika** porovnaj známe, zozbierané a čakajúce položky, vek a stavy trhov, dôvody vyradenia, resync a špičkovú RSS Inspectora. `discovery_complete: null` znamená neznáme pokrytie, nie chybu. Výpočet spusti na karte **Arbitráž**; rozhoduje sémantika, nezávislá rodina, režim, čerstvosť, dostupnosť a autorita víťaznej kópie trhu (noha sa overí v prúde, ktorý trh naozaj vyhral a ktorý stále ponúka práve jeden export), nie počet zobrazených cien. Výsledky nemajú napojenie na upozornenia.

Pre procesový log použi `tail -f` s vypísanou cestou `process.log`. Ohraničené natívne štarty zapisujú aj `ingest_status.json` do vlastného adresára, SynotTip vypisuje strojovo čitateľné meranie do logu. Pre CPU/RSS zberača nastav `COLLECTOR_PID` na jeho vypísaný PID a spusti `ps -o pid,etime,pcpu,rss,command -p "$COLLECTOR_PID"` (RSS v KiB na macOS).

## Reálne dáta: najprv povolenie a súhlas

Panel sa dá spustiť bez zberačov a bez upstream prevádzky:

```bash
"$PY" -B tools/odds_lab.py real inspector
```

Panel je na [127.0.0.1:8790](http://127.0.0.1:8790). Nepreberá offlinové exporty ani ich históriu. Overuje stávkovku a natívne ID zdrojov na každom známom porte; pripoj iba dôveryhodné lokálne procesy. Bet365 a Chance možno pripojiť na ich určené porty, ale lab ich nespúšťa. Prázdny receiver Bet365 ostáva bez cien; dnešný natívny adaptér Chance má zber vypnutý. DOXXbet nemá pripojený ohraničený export.

**Zatiaľ nespúšťaj nasledujúce príkazy.** `--approved` znamená doložené oprávnenie na automatizovaný read-only zber u každého vybraného zdroja a nový výslovný súhlas používateľa s týmto konkrétnym spoločným oknom. Historická úspešná požiadavka, pôvodný súhlas ani prítomnosť karty v paneli nestačia. Ak je potvrdená len podmnožina, uveď len jej členov; ak zdroj vyžaduje prísnejšie hranice, tieto príkazy ešte nepouži.

```bash
# Samostatná Fortuna; po schválení vyber analogicky tipos, nike alebo synottip.
"$PY" -B tools/odds_lab.py real fortuna --approved

# Jeden spoločný štart, len ak sú schválené všetky uvedené zdroje.
"$PY" -B tools/odds_lab.py real inspector fortuna tipos nike synottip --approved
```

Ak už reálny Inspector beží, v druhom príkaze `inspector` vynechaj. Ohraničený čas plynie každému zberaču samostatne. Proces po chybe alebo po limite sám skončí; ostatné procesy pokračujú. Žiadny automatický reštart.

| Zdroj | Rozsah po schválení | Pred štartom / počas pozorovania |
|---|---|---|
| Fortuna | 300 s, ≤1 800 HTTP štartov (≥0,25 s PREMATCH a ≥0,5 s LIVE), jeden WS upgrade, jeden LIVE REST worker | Doložiť povolenie tohto okna vrátane existujúceho limitu 500 sledovaných LIVE zápasov. Zmerať PREMATCH od prvého priechodu, vek LIVE detailov a medzery po rozpore; nie je to soak ani test reconnectu. |
| TIPOS | 300 s, ≤600 HTTP štartov (≥1 s na každý z dvoch pruhov), jeden SignalR WS, najviac päť rozpracovaných invokácií | Potvrdiť natívny PREMATCH/push vrátane odberov podľa katalógu. Sledovať čas prvého úplného priechodu, objem a súlad súpisu s detailom. |
| Niké | 300 s, ≤300 HTTP štartov (≥1 s spoločne), jeden WS | Potvrdiť REST aj push témy. Sledovať 12 s cenu po trhu; čiastočný patch ju neobnovuje. Dávka štyroch tém nepokrýva veľkú LIVE ponuku v limite. |
| SynotTip | 90 s, ≤30 HTTP štartov, ≥1 s, jedna SSE a najviac jeden LIVE detail | Najprv povolená natívna trasa od prevádzkovateľa/oprávneného poskytovateľa. Overiť plnú snímku a detailovú zmenu; bez prirodzenej zmeny je výsledok nejednoznačný. Bez PREMATCH. |
| DOXXbet | Nespúšťa sa | Posledná ohraničená E_ sonda skončila na správe bez spoľahlivej atribúcie a nemá `/odds/v1`. Najprv vyriešiť atribúciu, doložiť oprávnenie a export v schválenom runneri; obyčajné `serve` nie je náhrada. |
| Bet365 | Neaktívny pasívny konektor | Chýba povolený zdroj aktuálnej ponuky. Bez nového anonymného probe alebo automatizácie Chrome; nahrávky patria výhradne do `offline`. |
| Chance SK | Neaktívny pasívny konektor | Natívny katalóg predtým vrátil 403, `build()` cielene neotvára sieť. Potrebný oprávnený zdroj; overiť stránkovanie a obnovu LIVE bez zamieňania rodiny Tipsport. |

Natívne štarty Fortuny, TIPOS a Niké zastavia nové prenosy pri strope, odmietnutí, presmerovaní, challenge, chybe transportu alebo ukončení LIVE relácie. Bez reconnectu; už rozpracovaná požiadavka môže skončiť počas zatvárania (tvrdá poistka +5 s). Dokumentované 404 Fortuny bez odmietnutia ostáva bežným chýbajúcim detailom. Po prvom spoločnom behu porovnaj percentá až voči nezávislému povolenému súpisu. Čerstvosť, pokrytie, odbery ani spotreba namerané offline nepreukazujú prevádzkovú kapacitu.

## Overenie labu

Použitý je `venv/bin/python` 3.11.15 zo súrodeneckého `bookmaker-ingestion`; offline sada a izolované demo prešli aj na `venv314/bin/python` 3.14.10. Regresie poistiek: `"$PY" -B tools/test_odds_lab_native.py`. Brány aktuálnych exportov: `check_inspector.py <kľúč> --root <worktree> --inspector ../odds-inspector-history` zo skillu `bookmaker-integration`.

Spoločný loopback beh: 7 stávkoviek, 14 zdrojov, 1 711 PREMATCH a 1 035 LIVE udalostí podľa dvojice režim/ID. Chromium zobrazil všetky karty, oba režimy a Bet365 detail po prehratej zmene. `/api/feed` obsahoval Bet365 `474735786: 6,50 → 6,75` a `474735787: 1,10 → 1,09` len v jeho LIVE histórii. Odpojenie a resync Niké nezmenili ostatné zdroje. Kontrolné dáta dali dve arbitráže 2,9 % (PREMATCH aj LIVE) a odmietli expirované, pozastavené, chýbajúce, neklasifikované, blokované, neporovnateľné a zmiešané vstupy aj pár Chance/Tipsport. Fortunu, TIPOS a Niké sme spustili cez ich natívne adaptéry s loopback odpoveďami a overili obidva exportné režimy. Žiadne nové reálne meranie sa neuskutočnilo.

Zaznamenané odpovede stávkovky pre offline testy. Pred pridaním súboru spusti
`python .opencode/skills/bookmaker-integration/scripts/capture_summary.py <súbor> --strict` – záznam nesmie
obsahovať cookies, tokeny, session ani osobné údaje. Ku každému súboru sem napíš, kedy a ako vznikol.

## Záznamy (všetky 25. 12. 2026, ~22:00–22:10 UTC)

Vznik: vlastná izolovaná Chrome inštancia (čerstvý profil, remote-debugging port 9333–9337) na MacBooku;
karta `https://www.chance.sk/kurzy`, požiadavky `fetch()` v kontexte stránky (rovnaká cesta ako produkčný
kolektor Tipsportu). Len READ verejnej ponuky, žiadne prihlásenie. `capture_summary.py --strict`: bez
prihlasovacích údajov. Surové (negzipované) kópie a porovnávacie skripty: `/tmp/chance-verify/` (mimo repo).

- `overview-prematch.json.gz` – `POST /rest/offer/v2/offer?limit=3000`
  (telo `{results:false, highlightAnyTime:false, limit:3000, order:"DATESTART", matchViewFilters:[], withLive:false}`).
  Odpovedať 200, 1 649 702 bajtov, `pagination.nextPage=false` (celá ponuka v jednej stránke):
  1043 unikátnych zápasov, 24 superšportov. Bajtovo identická s odpoveďou tipsport.sk okrem 3 kurzov,
  ktoré sa medzi dvoma fetchmi (~15 s) pohli (dôkaz 1:1 kanála – VERIFICATION.md).
- `detail-8834443.json.gz` – `GET /rest/offer/v3/matches/8834443?fromResults=false` (Česko U20 – Nórsko U20).
  200, 65 tabuliek, 923 buniek. Párový fetch s tipsport.sk 5 s po ňom: 923/923 buniek zhodných
  (ID bunky + eventId + kurz). Tabuľka `tid2315453524` má druhý box bez buniek → `complete=False`.
- `detail-8834445.json.gz` – `GET /rest/offer/v3/matches/8834445?fromResults=false` (Kanada U20 – Švajčiarsko U20).
  200, 408 trhov / 877 buniek po mapovaní.

Poznámka k Cloudflare: detail chance.sk je intermitentne za `cf-mitigated: challenge` (403 HTML výzva);
v ten deň ~5 z 8 pokusov naprieč čerstvými profilmi. Záznamy vyššie sú úspešné (200) odpovede; challenge
sa neobchádzal – len sa zaznamenal ako diagnostika (VERIFICATION.md).

# Tipsport PRE-MATCH – očistené športové REST snímky

Zdroj: používateľov manuálny záznam hádzanej z 5. 11. 2026 13:59:59–14:00:23 UTC,
pôvodne roztriedený v ignorovanom `assets/tipsport_prematch_hadzana_fixtures/`.
Florbalová a ešportová ponuka (`offers/florbal_14.json`, `offers/esporty_188.json`) pochádzajú
z ďalšieho používateľovho manuálneho záznamu z 5. 11. 2026 22:56 (záložky florbal a ešporty).
Tento priečinok obsahuje iba vybrané športové JSON odpovede, nie HAR, hlavičky,
cookies, autentifikáciu, identifikátory relácií ani surové WebSocket rámce.

- `sports_tree_snapshot.json`: `GET /rest/offer/v6/sports`, dynamický navigačný katalóg.
- `top_matches_context.json`: `GET /rest/offer/v1/matches/top`; obmedzený TOP výber,
  nie kompletný katalóg kurzov a nie dôkaz predzápasovej fázy.
- `offers/supersport_20.json`: `POST /rest/offer/v2/offer?limit=75`, `type=SUPERSPORT,id=20`.
- `offers/competition_6021.json`, `offers/competition_9703.json`: rovnaký endpoint,
  `type=COMPETITION` s uvedeným ID súťaže (nie ID ročníka).
- `offers/florbal_14.json`, `offers/esporty_188.json`: rovnaký endpoint, `type=SUPERSPORT`
  pre Florbal (id 14) a Ešporty (id 188) z používateľovho manuálneho záznamu z 5. 11. 2026
  22:56 (dotknuté záložky `/kurzy/florbal-14` a `/kurzy/esporty-188`). Florbal má 8 zápasov
  a jednu natívne vypnutú bunku; ešportová odpoveď má `oppsTab` s pevnými 5 slotmi, kde sú
  chýbajúce bunky `null`, plus outright trhy (víťaz podujatia) a presne nulovú výplň
  `{id:0,eventId:0,label:"",odd:1,bettingEnabled:false}`, ktorá je prázdna bunka (nie trh).
- `match_detail_8424987.json`: `GET /rest/offer/v3/matches/8424987`, Viborg Ž – Esbjerg Ž,
  natívne tabuľky, boxy, podmienky a výbery vrátane polčasov, tímových gólov a handicapu.

Sú to statické historické snímky. Ponuky boli načítané s `withLive=true` a len pre záložku
Zápas; záznam neobsahuje prijatú predzápasovú kurzovú aktualizáciu. Testy ani mock
nesmú z týchto dát odvodiť potvrdenú fázu či kontinuitu. Normalizované snímky majú
vždy `usable: false`; scanner ich na arbitráž nepoužíva.

Testy a napodobenina čítajú tieto balíkové súbory cez `PREMATCH_FIXTURE_DIR`.
Nie sú závislé od ignorovaného `assets/`; adresár `surebet/` sa prenáša aj panelovou
aktualizáciou servera. Podrobné dôkazy a obmedzenia sú v
[analýze predzápasovej ponuky](../../../../docs/tipsport-prematch-discovery.md).

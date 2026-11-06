# Analýza zdrojov kurzov – slovenské stávkovky (7. 11. 2026)

Zistené z verejných stránok (Chrome → Network a JS balíky), bez prihlásenia. Pravidlo projektu platí:
len verejné dáta v šetrnom tempe (≤ 1 request/s), žiadne obchádzanie CAPTCHA, blokovania ani proxy.

| Stávkovka | Trvalé spojenie | REST (JSON) | Stav v projekte |
|---|---|---|---|
| Niké | vlastný WebSocket `wss://push.nike.sk/ws/push` (subscribe na cesty, snapshot cez REST, sekvencie, ping 1,25 s) | áno, kompletné | nové |
| DOXXbet | SignalR `https://offer-signalr-web-svk.doxxbet.sk/signalr` (udalosť `EventChanged`) | áno (POST) | nové |
| Fortuna | STOMP cez SockJS `https://ws-offer.ifortuna.sk/stomp`, staršie `/fortunaws` | áno | `fortuna.py` – len hlavný výsledok, na serveri vypnutá |
| Tipos | – | stávkový web nenájdený (tipos.sk/sportove-tipovanie = 404) | – |
| Tipsport | (cez PulseScore: REST + WebSocket) | – | beží |

## Niké (nike.sk)
Základ: `https://www.nike.sk/api-gw/nikeone`
- `GET /v1/menu` – strom športov a súťaží (`items[]`: `slug` napr. `/futbal/slovensko/nike-liga`, `boxId`, `sportId`).
- `GET /v1/init-data/portal?prematch=true&live=true&results=false` – úvodné dáta.
- `GET /v1/boxes/search/portal?menu=/futbal&prematch=true&live=true&results=false&ts=…` – zoznam zápasov
  s hlavnými kurzami. Odpoveď: `sportEvents[]` (`sportEventId`, `participants[2]`, `expiration` = začiatok,
  `tournamentName`, `isLive`), `markets[]` (`marketId`, `name`), `bets[]` (`betId`, `marketId`, `sportEventId`,
  `header`, `selectionGrid[][]` → `{name, odds, enabled, locked, tip}`), `hasMoreBets` (stránkovanie).
- `GET /v1/boxes/extended/sport-event-id?sportEventId=ID` – **všetky trhy jedného zápasu** (~300 kB).
- WebSocket push: `__CONFIG__.pushWsUrl = wss://push.nike.sk/ws/push`, klient sa prihlasuje na cesty
  (`subscribePath`), pri výpadku načíta snapshot cez REST a kontroluje poradie správ.

## DOXXbet (doxxbet.sk)
Základ: `https://www.doxxbet.sk`, väčšinou POST s JSON telom.
- `POST /offer/GetWholeMenu`, `/offer/GetMainMenu`, `/offer/RegionLeagueCupMenu`, `/offer/GetLeagueCupMenu` – menu.
- `POST /offer/GetOfferList` – `{sportEvent:-1, sport:-1, region:-1, leaugeCup:-1, live:1, date:-1, top:1}`.
- `POST /offer/GetOfferListByEvents` – `{eventsId: "id1,id2"}`.
- `POST /offer/GetOfferEventDetail` – `{eventId: ID}` – detail zápasu (všetky trhy).
- Formát: `EventChanceTypes[]` (`EventID`, `EventName` „A vs. B“, `EventDate`, `ChanceTypeName` napr. „Výsledok“,
  `LiveBetting`), `Odds{ "<chanceTypeId>_<tip>": {OddsRate, Status, TipType 1/X/2/1X/X2/12} }`, `Labels` (názvy).
- SignalR hub (aktuálna ponuka): `https://offer-signalr-web-svk.doxxbet.sk/signalr`, správa
  `EventChanged(eventID, gamePart, time, score, liveBettingView, eventDate)`. Notifikácie: `notifications-hub-svk.doxxbet.sk`.

## Fortuna (ifortuna.sk)
Základ REST: `https://api.ifortuna.sk/offer` (podrobne v `surebet/providers/fortuna.py`):
`/structure/api/v1_0/sports`, `/structure/api/v1_0/tournament/{id}/matches`,
`/markets/api/v1_0/fixtures/markets/overview?fixtureIds=…`.
- WebSockety (z `cms-client/configuration/web_global`): `miniscoreboardWebSocketUrl = https://ws-offer.ifortuna.sk/stomp`
  (STOMP/SockJS – ponuka), `inAppWsUrl + /anonymous-ws`, `/notifications`, staršie `/fortunaws`.
- Doplniť: všetky trhy (nielen „Výsledok zápasu“), automatický zoznam turnajov, test zo servera.

## Ďalší postup
1. Fortuna: všetky trhy + test zo servera. 2. Niké: REST zdroj (menu → zoznam → detail pre kandidátov).
3. DOXXbet: REST zdroj. Najprv len do histórie (SILENT_BOOKS), po dni vyhodnotiť. WebSockety až potom.

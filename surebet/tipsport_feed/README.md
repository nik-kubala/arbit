# Tipsport.sk LIVE – parser a živý feed

Rekonštruuje stav live kurzov Tipsport.sk z REST snapshotov a Socket.IO udalostí `LE` (zápasy) a
`LMEG` (kurzy) s verzionovanými JSON Patch zmenami. Dáta prichádzajú dvoma cestami:

- **offline:** zachytené záznamy v `fixtures/` (testy, analýza),
- **živo:** Chrome rozšírenie číta otvorenú kartu Tipsportu v bežnom Chrome a posiela dáta lokálnemu
  receiveru. Receiver ich spracuje rovnakým parserom a sprístupní scanneru len potvrdene aktuálne kurzy.

Dokumentácia: [architektúra a protokol](../../docs/tipsport-live-feed.md) ·
[zistenia](../../docs/tipsport-observations.md) · [známe problémy](../../docs/tipsport-known-issues.md).

## Čo je overené

| Oblasť | Overenie |
|---|---|
| Parser, verzie, JSON Patch (vrátane `copy`), resync | offline testy + prehratie záznamov |
| Receiver: stav, kontinuita, bezpečnosť HTTP, provider | `tests_live.py` (simulované rozšírenie) + výrez skutočného živého prúdu |
| Rozšírenie end-to-end (12 scenárov) | `e2e.py` v Chrome for Testing proti napodobenine, bez Tipsportu; aj odhlásenie namespace a nepodporovaná binárna udalosť |
| Skutočný Tipsport v bežnom Chrome 156 | snapshoty a aktualizácie aj s rozšírením 0.1.2; F5, zatvorenie karty, strata verzií + resync, reštart receivera, vizuálna zhoda kurzov s 0.1.0 (5. 11. 2026) |
| Neoverené na Tipsporte | sieťový výpadok WebSocketu, auto-resync, konkrétne SPA odhlásenie namespace a binárna udalosť – pozri known-issues |

## Spustenie na Macu (bežný Google Chrome)

**1. Receiver** (v koreni projektu, nechaj bežať v samostatnom okne Terminálu):

```bash
cd ~/Projekty/surebet-scanner
source venv/bin/activate
python -m surebet.tipsport_feed.receiver
```

Stav: http://127.0.0.1:8765/ · kurzy naživo: http://127.0.0.1:8765/odds · JSON: `/status`, `/snapshot`.

**2. Rozšírenie** (raz):

1. V Chrome otvor `chrome://extensions` a vpravo hore zapni **Režim pre vývojárov**.
2. **Načítať rozbalené** → vyber priečinok `surebet/tipsport_feed/chrome_extension` v projekte.
3. Pri rozšírení „Surebet – Tipsport LIVE“ si skopíruj **ID** (32 písmen). Odporúčané: receiver spúšťaj
   s `--extension-id TO_ID`, potom prijme dáta len z tohto rozšírenia.
4. Po zmene kódu rozšírenia klikni pri ňom na šípku **obnovenia**.

**3. Tipsport:** otvor https://www.tipsport.sk/live a obnov stránku cez **Cmd+R** (alebo F5).
Lištu „…začal ladiť tento prehliadač“ nezatváraj. Kartu nechaj otvorenú, ideálne samostatnú
(nie tú, kde vypĺňaš tiket).

**4. Kontrola:** http://127.0.0.1:8765/odds má zelený pruh **CONNECTED** a kurzy sa pri zmene žlto
zvýraznia. Na http://127.0.0.1:8765/status musí byť `usable: true`, `streams.LE.stale: false` aj
`streams.LMEG.stale: false`. Sleduj rast `updates_received` a verzií oboch streamov; `socket.data_age`
je vek posledného rámca zo stránky, nie vek poslednej zmeny ceny.
Pri **STALE** obnov kartu Tipsportu cez Cmd+R alebo v popupe rozšírenia **Obnoviť kartu**.
Pri **DISCONNECTED** skontroluj, či je karta otvorená a lišta ladenia nezrušená.

**5. Scanner** (na tom istom Macu) – do `.env`:

```
TIPSPORT_SK_LIVE=1
TIPSPORT_SK_LIVE_URL=http://127.0.0.1:8765
```

Scanner použije Tipsport SK kurzy len pri stave CONNECTED (`python -m surebet.main`; LIVE musí byť
zapnuté, `LIVE_ENABLED=1`). Server s Linuxom sa na receiver Macu nepripojí (len 127.0.0.1).

Mapujú sa iba hlavné winner trhy (`h2h`, `h2h_regtime`). Ostatné kurzy ostávajú v parseri a na `/odds`,
ale nepoužívajú sa na arbitráž, kým nie sú potvrdené pravidlá ich vyhodnotenia.

## Príkazy pre vývoj

```bash
python -m surebet.tests                          # všetky testy (aj tipsport_feed.tests a tests_live)
python -m surebet.tipsport_feed                  # offline prehratie fixtures/updates_tezt.jsonl
python -m surebet.tipsport_feed.receiver --record /tmp/tipsport-capture.jsonl   # živý záznam na analýzu
python -m surebet.tipsport_feed.e2e              # E2E rozšírenia proti napodobenine (Chrome for Testing)
python -m surebet.tipsport_feed.devmock          # samotná napodobenina na http://127.0.0.1:8790/live
```

E2E potrebuje Chrome for Testing (bežný Chrome nevie `--load-extension`). Ak chýba:
`npx @puppeteer/browsers install chrome@stable` alebo `--chrome CESTA`. Proti skutočnému Tipsportu sa
nespúšťa žiadny automatizovaný prehliadač.

## Moduly

| Modul | Úloha |
|---|---|
| `jsonpatch.py` | JSON Pointer a JSON Patch: `add`, `remove`, `replace`, `move`, `copy` |
| `stream.py` | verzia, medzery, stale stav, odkladanie správ pred snapshotom, ignorovanie starších snapshotov |
| `feed.py` | spojenie LE a LMEG cez ID, normalizácia, zmeny kurzov, katalóg názvov trhov, `ingest()` |
| `models.py` | normalizované dataclasses, `FeedMessage`, `SnapshotMessage`, `TransportEvent` |
| `source.py` | rozhranie `TipsportFeedSource`, `follow()`, `replay()`, `parse_socketio_frame()`, offline záznam |
| `receiver.py` | živý zdroj z rozšírenia (`ExtensionFeedSource`), stav, HTTP server, CLI |
| `chrome_extension/` | MV3 rozšírenie (iba čítanie, `chrome.debugger` + CDP Network) |
| `devmock.py`, `e2e.py` | napodobenina Tipsportu a E2E test rozšírenia |
| `../providers/tipsport_sk_live.py` | LIVE provider scannera (`TIPSPORT_SK_LIVE=1`) |

## Rozhranie zdroja

`TipsportFeedSource` (`source.py`) oddeľuje transport od stavu: `snapshots()` vráti REST stavy,
`messages()` udalosti v poradí prijatia. Živý zdroj v prúde posiela aj `SnapshotMessage` (stránka
stiahla nový snapshot) a `TransportEvent` (stav spojenia). `follow(source, feed)` ich spracuje.
Oprávnený zdroj (oficiálne alebo partnerské API) sa dá napojiť tým istým rozhraním bez zmeny parsera.

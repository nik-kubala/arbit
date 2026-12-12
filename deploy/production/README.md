# Produkcia proxmox2 – vlastníctvo a synchronizácia

Strojový manifest: `manifest.json` (komponenty, revízie, interpretery, stav hashov).
Snímok jednotiek: `systemd/` a `effective.tsv`, obnova `./pull.sh`.

## Kto vlastní čo

| Oblasť | Zdroj pravdy | Pravidlo |
|---|---|---|
| Bežiaci kód služieb | proxmox2: efektívny `PYTHONPATH`/`ExecStart` (`effective.tsv`) | Repo musí niesť tie isté súbory; rozdiel rieši hash porovnanie, nie najnovšia vetva. |
| AGENTS.md, `.omp/`, `docs/`, ostatné `*.md` | MacBook | Na server nepatria. `.gitattributes` ich vylučuje z `git archive` (`export-ignore`). |
| Tajomstvá (`/etc/surebet-server/*.env`, proxy, cookies) | iba server | Do repa iba `*.env.example` s `<redacted>`. |
| Runtime dáta (`/var/lib/surebet-server`) | iba server | DB, história, generácie, AdaptiveRate, Review Queue sa nesťahujú. |
| `graphify-out/`, `__pycache__`, JSON/JSONL stav, snímok systemd | generované | Reprodukovať (`graphify`, `pull.sh`), nesynchronizovať. |

## Nasadenie zmeny

1. Commit na Macu, testy `uv run --no-project --python 3.11|3.14 --with-requirements requirements.txt python -m surebet.tests` v dočasnom adresári (testy zapisujú stav do cwd).
2. `git archive` commitu → `/opt/surebet-server/releases/<rev>[-účel]` (bez `*.md`, `docs/`, `.omp/`).
3. Pin jednou drop-in konfiguráciou (`PYTHONPATH`, prípadne `ExecStart`), záloha + `rollback.sh` v `/opt/surebet-server/backups/<účel>-<čas>/`.
4. Reštart iba dotknutej jednotky. Po reštarte Inspectora obnov hľadanie arbitráží: loopback `POST /api/arb/start` s pôvodným vkladom (aktuálne 100).
5. `./pull.sh` a aktualizuj `manifest.json`.

## PREMATCH panel bez hesla

Prístup k Inspectoru je iba cez SSH tunel `ssh -L 8790:127.0.0.1:8790 proxmox2` (alebo iný lokálny port).
Panel „Prevádzka → Ovládanie PREMATCH zberu“ sa načíta sám, bez hesla.

```
prehliadač (loopback, SSH tunel)
  → Inspector :8790  (Host loopback, POST: Origin == Host + X-Surebet-Operator: 1 + JSON)
  → /run/surebet-server/collection-ops.sock  (0660 root:surebet-server)
  → broker (root, socket-activated) overí SO_PEERCRED uid == surebet-server
  → pevné akcie start/stop/start_all/stop_all/review/recover s confirm:true → surebetctl prematch-start|prematch-stop|resume
```

- Žiadne heslo ani token v prehliadači, cookies, localStorage ani URL. `collection-operators.json` sa už nepoužíva.
- Štart vyžaduje aktívny a schválený guard; zdroje so STOP/ACCESS-STOP/denied sa nespustia („Spustiť dostupné zdroje“ ich preskočí).
- Riadok zdroja ukazuje jednotku, beží/nebeží, pauzu operátorom, ingestion (Inspector `/api/ops`), čas posledného
  potvrdenia trhu (`market_confirmed_at` – jediný dôkaz čerstvých kurzov) oddelene od príjmu dávky Inspectorom
  (`last_batch`), generáciu brány a grant (Niké/Stake: CAS claim aktuálnej generácie) a obmedzenie s druhom:
  upstream odmietnutie, dočasná pauza zberača, zastaraný miestny záznam automatu, centrálny zákaz.
- **Obnova…** zobrazí incident, príčinu, review a čo obnovu blokuje. „Pokus o obnovu…“ (`recover`) je povolený len keď:
  stav je odmietnutie brány (`denied`/`auth_required`/`rate_limited`/`challenge`) alebo natívny `access_stop`;
  guard je aktívny a schválený; zdroj je zapnutý; pre tento incident je review s dôkazom; vlastný zákaz zberača
  (`blockedUntil`) uplynul; odmietnutie sa nevrátilo do hodiny po predošlej obnove. Inak 409 s dôvodom.
- `recover` volá `surebetctl resume ZDROJ` s očakávaným stavom, ktorý broker overil (brána: `--expect-row` riadok
  `sites.json` + `--expect-generation`; Fortuna/Tipos: `--expect-sha256` obsahu `ACCESS-STOP`). Brána ho porovná pod
  zámkom `sites.lock` (`SiteStates.set`), Fortuna/Tipos po presune markeru; zmena medzi overením a zápisom = kód 4,
  nič sa nezmení (marker sa vráti), audit `incident_changed`, 409. Úspech: brána denied→enabled a nová generácia;
  Fortuna/Tipos: `ACCESS-STOP` sa presunie do `<lib>/<zdroj>/access-stop-history/`, nemaže sa; potom `prematch-start ZDROJ`.
  Audit `requested` → `command_completed` s `generation_before/after` a `grant`. Panel hlási „obnova overená“ až keď zdroj
  po obnove potvrdil trh (`market_confirmed_at` > začiatok obnovy, nie len prijatá dávka); nové odmietnutie = „obnova zlyhala“ a nový incident.
- Z panelu sa neobnovuje: prah HTTP 401 SYNOTtipu (`scoped_access_stop`), centrálny zákaz, neznámy stav. Tie ostávajú na SSH postup.
- Obnova po STOP guardu ostáva iba cez SSH: `surebetctl collection on` (po diagnostike príčiny).
- Audit: `/var/lib/surebet-server/collection-ops/audit.sqlite3`, aktér `inspector-panel pid=… uid=…`. Odmietnutý peer sa zapíše do journalu jednotky `surebet-server-collection-ops`.
- Broker beží ako predvolený root systémovej jednotky. Na systemd 257.13 s touto izoláciou explicitné `User=root` odobralo `CAP_SETUID`: `runuser` nedokázal prepnúť na `surebet-server` a panel vrátil 503. Pred nasadením spusti ako root `bash deploy/test-collection-ops.sh` (dočasná jednotka, iba kontrola UID). Nevypínaj `NoNewPrivileges` ani nespúšťaj zapisovač brány ako root.
- Vedomé zvyškové riziko: lokálny proces bežiaci ako `surebet-server` môže volať panel API rovnako ako už dnes `/api/arb/start`. Kamarátov RO prístup (`ro-proxy` :8795) `/api/collection` nepúšťa.

## Upratanie servera 11. 12. 2026

- 71 prekrytých drop-inov → `/root/quarantine-20261211/dropins/` (efektívna konfigurácia všetkých jednotiek overená ako identická).
- Staré vydania, retesty, diagnostiky → `/opt/surebet-attic-20261211/` (`MOVED.txt`).
- 2 569 `*.md` z vydaní (vrátane starých AGENTS.md a CLAUDE.md) → `/opt/surebet-attic-20261211/release-md*.tar.zst`.
- Pracovné adresáre `/root` → `/root/attic-20261211/`; tmpfs `/tmp` vyčistený, diagnostika v `/root/quarantine-20261211/`.
- `OPERATOR.md` nie je runtime ani deploy závislosť a na serveri už nie je; projekt neriadi.
- Rollback cieľ brány `bd2dc7ed` vrátený do `releases/`; `backups/synottip-mc-20261211-004024/rollback.sh` nastavuje `PYTHONPATH` explicitne (pôvodný drop-in bol prekrytý a odstránený).

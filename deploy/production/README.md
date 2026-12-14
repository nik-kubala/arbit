# Produkcia proxmox2 – vlastníctvo a synchronizácia

## Kontrolný bod R6 (14. 12. 2026)

`manifest.json` zachytáva zdrojové súbory podľa služby. `deployed_rev` pomenúva posledný nasadený balík, nie spoločný Git základ. `systemd/` a `effective.tsv` sú historické. Nepoužívať ich na obnovu bežiacich služieb.

R6 mení iba čítače Scanner a Inspector. Vektorový prenos R5, producenti a prahy GC ostávajú bez zmeny.

R6G (`0d0eef79d392`) mení len Inspector. Pri novom potvrdení úplnej ponuky používa rovnaké nemenné riadky cien a nové časy po jednotlivých trhoch. Skupina sleduje iba rôzne časové hranice. `models.py`, `ingestion/bridge.py` a `incremental.py` tvoria v jednom procese nedeliteľnú trojicu; Scanner má vlastné verzie v `overrides`. Nespúšťaj Scanner z adresára Inspectora: jeho neaktívny `main.py` nevie prepísať nemenné kurzy pri revalidácii.

Návrat R6G: `/opt/surebet-server/backups/r6-1214-0d0eef79d392/rollback.py --check`, potom rovnaký skript s argumentom `inspector`. Pred návratom R6D over príjem všetkých zdrojov a beh vyhľadávania. Tieto kroky nemenia register ani Review Queue.

R6D (`c1e8cd540330`) mení len Inspector. Pri čítaní JSON a NDJSON nahrádza riadky `market_confirmed` v súkromnej hlavičke postupne nemennými trojicami. Vektor, vstupy zdieľané s volajúcim a `OddsStore` sa nemenia. Scanner má v `overrides` aj predchádzajúce `contract.py` a `wire.py`. Pri návrate začni `/opt/surebet-server/backups/r6-1214-c1e8cd540330/rollback.py --check`, potom rovnaký skript s argumentom `inspector`. Pred ďalším krokom over príjem všetkých zdrojov a beh vyhľadávania.

R6C (`b18b9db85e6a`) mení len Inspector: počítanie spoločných rodín bez vytvárania kurzov a opätovné použitie prehľadu po hranicu platnosti zamietnutých trhov. Scanner má preto aj `bridge.py` z R6B v `overrides`. Pred návratom starších vrstiev najskôr over `/opt/surebet-server/backups/r6-1214-b18b9db85e6a/rollback.py --check` a použi ten istý skript s argumentom `inspector`. Po zahriatí skontroluj príjem všetkých zdrojov a beh vyhľadávania.

R6B (`1aa9eeca1465`) v oboch čítačoch zdieľa jednoduché významy trhov a počíta podpisy priamo z nemenných riadkov. Inspector používa tieto pohľady aj pre diagnostiku bez povýšenia na overenú identitu. Ostatné služby používajú pôvodný `contract.py` podľa manifestu. Návrat iba čítačov: `/opt/surebet-server/backups/r6-1214-1aa9eeca1465/rollback.py --check`, potom po jednej službe `inspector` a `scanner`. Register pri tomto návrate nemeníš.

Rozhodnutia Review Queue ani register nie sú v Gite. `event_match` nie je globálny alias. Pri `fxv1` musí súhlasiť celá schválená skupina, natívne identifikátory a presný výkop. Dôkaz platí iba pred výkopom a nenahrádza potvrdenie kurzov ani pravidlá vyhodnotenia stávky. Pri návrate dát over kontrolu zálohy pre každú vrstvu zvlášť, od najnovšej: dôkazy zápasov, trvalé väzby, rozhodnutia. Pri rozdiele stavu zastav obnovu. Neimportuj lokálne ID návrhov.

Pre každú službu vytvor samostatný adresár z `git archive HEAD` tohto kontrolného bodu. V úplnom klone nahraď každý súbor z `overrides` výstupom `git show <revízia>:<cesta>` z uvedeného predka. Ostatné súbory zo `source_paths` sa berú z kontrolného bodu. V adresári služby over `sha256` ako SHA-256 výstupu `sha256sum` pre všetky cesty zo `source_paths` v uvedenom poradí, bez prefixu `./`. Rozdiel znamená STOP. Príklad overenia bez zásahu do služieb, z koreňa čistého klonu:

```sh
python3 - <<'PY'
import hashlib, json, pathlib, subprocess

for c in json.loads(pathlib.Path("deploy/production/manifest.json").read_text())["components"]:
    digest = hashlib.sha256()
    for path in c["source_paths"]:
        ref = c["overrides"].get(path, "HEAD")
        data = subprocess.check_output(["git", "show", f"{ref}:{path}"])
        digest.update(f"{hashlib.sha256(data).hexdigest()}  {path}\n".encode())
    if digest.hexdigest() != c["sha256"]:
        raise SystemExit("STOP: " + c["unit"])
    print(c["unit"], len(c["source_paths"]), "OK")
PY
```

Ide o kód, nie o obraz servera. Zber a čítače používajú Python 3.13.5, requests 2.34.2 a orjson 3.13.0; iba vydanie Fortuny má navyše Brotli 1.2.1 na `PYTHONPATH` a `FORTUNA_SIDE_BATCH=200`. Automat používa Node 22.21.1. Zachovaj samostatné rozpočty, proxy, stav, ručné potvrdenie BetTrackera, nastavenia prístupu a guard na serveri. Pri aktívnom Stake nevracaj staršiu identitu.

## Kto vlastní čo

| Oblasť | Zdroj pravdy | Pravidlo |
|---|---|---|
| Bežiaci kód služieb | proxmox2: efektívny `PYTHONPATH`/`ExecStart` a `/proc/PID/root` | Porovnaj súbory podľa služby, nie podľa najnovšej vetvy. |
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

## MonacoBet PREMATCH

`surebet-server-monacobet` je samostatný natívny producent na `127.0.0.1:8773`,
nie karta automatu. Vyžaduje aktívny guard, schválenie a `monacobet` v centrálnej
konfigurácii aj v `sources.conf`. DIRECT, jeden worker, spoločný strop 1 požiadavka/s
pre katalóg, detaily aj presné overenie. `monacobet.env`: `BOOKMAKERS=monacobet`,
prázdne `INGEST_REMOTE`, rovnaký `INGEST_LOCK_DIR` a `SUREBET_OVERLAP_URL` ako Tipos.
Pracovný adresár `/var/lib/surebet-server/monacobet` vlastní aj `ACCESS-STOP`.

Scanner a Inspector potrebujú adresu v `INGEST_REMOTE`, Inspector aj `--export`,
`--ops-export` a `--ops-file`. Všetky tri služby musia mať rovnaký neprázdny
`INGEST_REMOTE_TOKEN` z `odds-export.env`. Overiť cez `POST /odds/v1/refresh`
a následný odber presného výberu s novým potvrdením. `GET /healthz` nestačí.
Samostatná pauza: `surebetctl prematch-stop monacobet`. Nepoužívať globálne
`apply` na zmenu jediného zdroja, môže spustiť aj starý LIVE prijímač.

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

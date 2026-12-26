---
name: offline-verification
description: Use when running this project's offline tests, troubleshooting PREMATCH export, AF_UNIX, missing modules or zero tests, or interpreting CI and Lean results.
---

# Offline overenie

Pred testom over vetvu, čistotu a SHA vo vlastnom worktree. Ak má začínať na aktuálnom
`origin/main`, over ho po fetchi; na čistej vyhradenej vetve použi iba fast-forward.
Pri rozdiele výsledkov porovnaj základ aj zmenu v rovnakej izolácii.

| Príznak | Čo skontrolovať |
|---|---|
| PREMATCH export zlyhá na kontrole umiestnenia | `surebet.tests` zapisuje do cwd, export cez `tempfile` musí ležať mimo neho. Daj im súrodenecké adresáre. |
| `AF_UNIX path too long` | Pred štartom Pythonu nastav krátky súkromný `TMPDIR`. Počítaj bajty celej cesty soketu vrátane prípony. |
| `ModuleNotFoundError` pri `verify-offline.sh` | Spusti z koreňa úplnej izolovanej kópie daného SHA vrátane `tools/`, s jej koreňom v `PYTHONPATH`. `unittest` odvodzuje modul z absolútnej cesty voči cwd. |
| `OK`, ale chýbajú testy | Porovnaj zoznam a počet spustených testov s očakávanými. Pri vlastnom `run()` over volania aj potrebné fixtures. |

Príklad z koreňa worktree (Bash, offline export s lokálnym mockom):

```bash
(
  set -eu
  repo=$(pwd -P)
  root=$(mktemp -d /tmp/sb.XXXXXXXX)
  trap 'rm -rf -- "$root"' EXIT
  mkdir "$root/work" "$root/tmp"
  cd "$root/work"
  env -i PATH="$PATH" HOME="$PWD" PYTHONPATH="$repo" TMPDIR="$root/tmp" \
    PHASE_B_LIVE_EXECUTION=0 python3 -B -m surebet.tipsport_feed.tests_prematch_export
)
```

Ku každému výsledku priraď hostiteľa, SHA, príkaz, rc a rozsah. Over konkrétne kroky CI:
`check_lean_static.py` bez `--lake` je statický audit. Zostavenie a audit s `--lake`
dokladaj ich výstupom podľa [pravidiel exekúcie](../../../surebet/execution/AGENTS.md).
Chýbajúci nástroj označ ako blokovanie na danom hostiteľovi. Zo skráteného logu bez
hraníc behu neurčuj celkové trvanie. Chýbajúcu kvótu označ ako neznámu.

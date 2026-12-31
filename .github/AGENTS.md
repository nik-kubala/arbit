# Offline CI

Pri úprave [workflow](workflows/ci.yml) zachovaj názvy povinných kontrol,
`contents: read`, pripnutie akcií na SHA a `persist-credentials: false`.
`setup-python` ukladá do cache iba dáta pip podľa `requirements.txt`.
Aj pri zásahu cache musí prebehnúť inštalácia a všetky testy.
Python testy zdieľajú skompilované moduly iba počas jednej úlohy
v `runner.temp`, mimo repozitára.

Úlohy **Python testy** a **Formálne overenie** spúšťajú po dve skupiny
na tom istom runneri. Každá má vlastný dočasný pracovný adresár.
Pri zmene skupín over, že chyba v ktorejkoľvek z nich ukončí úlohu
s nenulovým kódom. Samotné `wait` bez PID túto záruku nedáva.
Po oboch skupinách v **Python testy** spusti `python3 -m unittest surebet.tests_runner`
v novom dočasnom adresári pred kontrolou čistoty repozitára.

Lokálne spúšťaj jednotlivé príkazy z workflow s Pythonom 3.13 a Node 22.
Kontroly publikácie a overenia epizód spusti z koreňa repozitára takto:

```bash
export PYTHONPATH="$PWD"
(cd "$(mktemp -d)" && python3 -m surebet.inspector.tests_publication_verified)
(cd "$(mktemp -d)" && python3 -m unittest surebet.inspector.tests_episode_verification)
```

Testy publikácie majú vlastné `run()`. `unittest` ich samostatné funkcie
nenájde. Testy epizód sú metódy `unittest.TestCase`.
Po analytike spusti `python3 -m unittest tools.test_pair_consistency` v novom dočasnom adresári.
V ďalšom over rozklad podľa športov cez `python3 -m unittest tools.test_identity_mix`.
Redakciu logov a čakanie po HTTP 429 v Telegrame overuje
`python3 -m unittest surebet.tests_log_redaction` vo vlastnom dočasnom adresári.
V skupine `safety` spúšťaj aj `tests_adapter_replay`, `tests_pilot_engine`
a `tests_pilot_warm_parallel`. V samostatnom dočasnom adresári potom spusti
`python3 -m unittest surebet.execution.tests_r30_sub3s_and_24x7_dry`.
Synchronizáciu účtov s BetTrackerom over v novom
dočasnom adresári jedným volaním `python3 -m unittest` pre `surebet.execution.tests_r46_sync`,
`surebet.execution.tests_s6c_sync_history`, `surebet.execution.tests_s6c_sync_wal`
a `surebet.execution.tests_session_balance`.
Potom cez `python3 -m unittest` spusti `surebet.execution.tests_pilot_ledger`,
`surebet.execution.tests_r39_native` a `surebet.execution.tests_pilot_no_replay`,
každú sadu v novom dočasnom adresári.
`tests_leg_identity` potrebuje klienta Playwright
a lokálny Chrome (`CHROME_FOR_TESTING`); stránky sú izolované offline.
Chýbajúci prehliadač musí ukončiť kontrolu chybou.
Diagnostiku Servera spúšťa `unittest` v samostatnom dočasnom adresári cez
`surebet.inspector.redesign.tests_resources` a `surebet.inspector.redesign.tests_resource_backups`.
Výnimkou z dočasného pracovného adresára je
`bash deploy/phase-b/verify-offline.sh`, ktorý potrebuje koreň repozitára.

V úlohe **Phase B offline kontrola** spúšťaj `tests_probe_screenshots` a vybrané
testy odovzdania argumentov v `TestPhaseBRoProbeFunctional` v samostatných dočasných
adresároch. Celý `test_readonly_pilot.py` zahŕňa aj testy so skutočným prehliadačom.

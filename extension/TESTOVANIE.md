# Skúšobná verzia 1.14.0

Vetva: `codex/rychlejsi-zber-sk`. Na skúšku netreba meniť server ani vetvu `main`.

1. Zálohuj si priečinok aktuálneho rozšírenia (1.13.0), aby sa dalo vrátiť späť.
2. Rozbaľ skúšobný ZIP a nahraď súbory v priečinku, z ktorého máš rozšírenie načítané.
3. V Chrome otvor `chrome://extensions` a pri „Surebet zber kurzov“ klikni na obnovenie.
4. Obnov otvorené karty Fortuny, Niké, DOXXbetu a Tipsportu. Nastavenia servera a token ostávajú
   uložené v tom istom rozšírení. Používaj iba jednu aktívnu kópiu zberača.
5. V paneli sleduj čerstvosť kurzov, počty zápasov a prípadné blokovania počas 15–30 minút.
   Porovnaj s hodnotami pred aktualizáciou pri rovnakom tempe a podobnej ponuke zápasov.

Detaily už nečakajú na dvojminútovú pauzu celého kola. Najbližších 60 požadovaných detailov sa
plánuje po 30 s, ostatné po 60 s; horúci zoznam po 6 s (DOXXbet 10 s). Pri dlhej ponuke alebo
naplnenom limite trvá obnova dlhšie. Stropy tempa sa nezvyšujú. Fortuna nesťahuje ten istý
detail oddelene pre bežný a doplnkový zoznam. Tipsport naďalej robí len cielené overenie.

Návrat: obnov zálohované súbory 1.13.0, obnov rozšírenie a otvorené karty.

Lokálne overenie vývojárom: `node extension/tests.mjs`, `python -m surebet.tests`,
`python -m surebet.main --demo --once`. Testy rozšírenia nevolajú stávkovky ani server.

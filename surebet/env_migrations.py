"""Jednorazové úpravy súboru .env, ktoré prídu spolu s novou verziou kódu.

Panel pri každom uložení zapíše do .env všetky nastavenia, takže zmena predvolenej hodnoty v config.py sa na serveri
neprejaví. Používateľ 11. 11. 2026: „nechcem, aby si bol obmedzený serverovými nastaveniami – spýtaš sa, či môžeš niečo
zmeniť, a ja poviem ok alebo nie“. Schválená zmena sa preto zapíše sem; pri prvom štarte novej verzie sa vykoná RAZ
(značka v ENV_MIGRATIONS) a hodnotu potom možno v paneli znova zmeniť. Bez súboru .env (testy, vývoj) sa nič nezapisuje.
"""
from __future__ import annotations

import os

from . import envfile

KEY = "ENV_MIGRATIONS"

# (značka, {kľúč: hodnota}) – len pridávať na koniec, existujúce nemeniť.
MIGRATIONS: list[tuple[str, dict[str, str]]] = [
    # Nezávislý zberač Bet365 (Chrome): hokej a volejbal zo stránok súťaží, kolo cez všetky zoznamy trvá dlhšie ako 5 min.
    ("2026-11-11-bet365-zberac", {"OFF_SPORTS": "", "BET365_LIST_MAX_AGE_SEC": "600"}),
]


def apply(environ=None) -> list[str]:
    """Vykoná ešte nevykonané úpravy; vracia ich značky. Chyba zápisu nesmie zastaviť štart programu (rieši volajúci)."""
    environ = os.environ if environ is None else environ
    if not envfile.ENV.exists():
        return []
    env = envfile.read()
    done = [x for x in env.get(KEY, "").split(",") if x]
    values: dict[str, str] = {}
    new: list[str] = []
    for mark, vals in MIGRATIONS:
        if mark not in done:
            values.update(vals)
            new.append(mark)
    if not new:
        return []
    values[KEY] = ",".join(done + new)
    envfile.write(values)
    for k, v in values.items():          # aj pre práve bežiaci proces (systemd mohol načítať staré hodnoty)
        environ[k] = v
    return new

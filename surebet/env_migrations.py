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
    # 11. 11. 2026 večer overené v paneli: hokej je už zapnutý (OFF_SPORTS=none) a zoznamy platia 700 s – pôvodne navrhnutá
    # úprava (OFF_SPORTS prázdne, 600 s) by platnosť ZNÍŽILA, preto sa nevykoná.
    # Používateľ 11. 11. 2026 („Ok, predĺž“): cena z detailu zápasu v Chrome platí 15 min namiesto 5 – nezávislý zberač sa
    # k zápasom vzdialeným viac ako 3 h vracia raz za 10–20 min, inak server väčšinu handicapov/gólov zahadzuje. Tip sa pred
    # odoslaním aj tak overuje priamo na stránke (BET365_WEB_VERIFY) a starší ako BET365_MAX_SEND_AGE_MIN sa neposiela.
    ("2026-11-11-bet365-detail-15min", {"BET365_CHROME_MAX_AGE_SEC": "900"}),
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

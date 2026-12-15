"""Manual PREMATCH rules. Amounts in EUR, time in Europe/Bratislava."""
import re

from .owner_stake import owner_record

DEFAULTS = dict(leg_limit=15, daily_limit=4, daily_cap=0, start="08:00", end="22:00",
                spacing=0, two_only=True)


def validate(rules: dict) -> dict:
    if not isinstance(rules, dict) or rules.keys() != DEFAULTS.keys() or type(rules["two_only"]) is not bool:
        raise ValueError("Neplatné pravidlá")
    for key in ("start", "end"):
        if not isinstance(rules[key], str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", rules[key]):
            raise ValueError("Neplatný čas")
    if rules["start"] == rules["end"]:
        raise ValueError("Začiatok a koniec musia byť rôzne")
    for key, low, high in (("daily_limit", 1, 10000), ("spacing", 0, 1440)):
        if type(rules[key]) is not int or not low <= rules[key] <= high:
            raise ValueError("Neplatný počet alebo rozostup")
    for key in ("leg_limit", "daily_cap"):
        value = rules[key]
        if type(value) not in (int, float) or not 0 <= value <= 1_000_000 or round(value, 2) != value:
            raise ValueError("Neplatný limit vkladu")
    return rules


def policy() -> dict:
    record = owner_record()
    stake = record.get("total_stake")
    if type(stake) not in (int, float) or not 1 <= stake <= 1_000_000:
        raise ValueError("Neplatný spoločný vklad")
    return dict(validate(record.get("execution", DEFAULTS)), stake=stake)

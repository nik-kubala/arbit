"""R12: porovnanie výplat pri riadnom dohraní, zvlášť odklad. Nie publikačný gate.

Predpoklad: totožný zápas v pôvodnom formáte a poradí, platné stávky.
Dôkaz: R9 settlement.md a prílohy HP k 14.12.2026. Neznámy typ sa nededí
z rodiny trhu ani od inej stávkovky. Výnimky (skreč, golden set, zmena
formátu, prerušenie) nemožno preniesť z pravidiel riadneho dohrania.
"""
from __future__ import annotations

from .ingestion.contract import Semantics
from .ingestion.semantics import engine_market
from .settlement import INCOMPATIBLE, UNVERIFIED, VERIFIED

# Rodina a preukázaná hranica pre odklad bežného časovo ohraničeného zápasu.
# Fortuna §14.1; TIPOS čl.14/9; Niké §14.1; PERIX 7.1; Tipsport §14.1.
# SYNOTtip §13.1 f vs §14.1 nejednoznačné. Zhoda jednej hranice nestačí.
_BOOKS = {
    'FortunaSK': ('Fortuna', 'D+1'), 'Tipos': ('Tipos', 'D+2'), 'NikeSK': ('Nike', '24h'),
    'MonacoBetSK': ('PERIX', '12h'), 'TipsportSK': ('Tipsport', '12h'),
    'Synottip': ('Synottip', None), 'Stake': ('Stake', '48h'),
}

# (šport, zdroj, typ) -> úplný kľúč bez čísla, presný natívny názov.
# RT: Fortuna/Tipsport/SYNOTtip §15.2, Niké §15.1, TIPOS 14/7, PERIX 7/3,
# Stake Soccer. OT len pri výslovnej ponuke, nie „do rozhodnutia“ (Niké §14/6).
# TIPOS 24/182: bez odlíšenia čl.11/8 c,d nepoznáme výplatu ani na polke.
# TIPOS 27/28: vlastné góly (14/7a). Basketbal 2-way: chýba pravidlo
# pri konečnej remíze bez OT (Fortuna nápoveda 401).
_RULES = {
    'handball': {
        ('Tipos', '25'): ('rt_totals', 'Celkový počet gólov'),
        ('FortunaSK', 'ufo:mtyp:0y-05'): ('rt_totals', 'Počet gólov v zápase {x}'),
        ('FortunaSK', 'ufo:mtyp:0y-06'): ('home_rt_totals', '{h} počet gólov v zápase {x}'),
        ('FortunaSK', 'ufo:mtyp:0y-07'): ('away_rt_totals', '{a} počet gólov v zápase {x}'),
        ('NikeSK', '205'): ('rt_totals', '{h} - {a}: Počet gólov'),
        ('NikeSK', '210'): ('away_rt_totals', '{h} - {a}: {a} počet gólov hosti'),
        ('NikeSK', '409'): ('rt_ah', 'Handicap'),
        ('FortunaSK', 'ufo:mtyp:0y-04'): ('rt_ah', 'Handicap v zápase {x}'),
        ('Tipos', '19'): ('h2h_regtime', 'Zápas'),
        ('NikeSK', '364'): ('h2h_regtime', 'Zápas'),
        ('TipsportSK', 'WINNER_3W-1/1'): ('h2h_regtime', 'Výsledok zápasu'),
    },
    'basketball': {
        ('FortunaSK', 'ufo:mtyp:0i-07'): ('pts_totals', 'Počet bodov (vrátane predĺženia) {x}'),
        ('FortunaSK', 'ufo:mtyp:0i-08'): ('home_pts_totals', '{h} počet bodov (vrátane predĺženia) {x}'),
        ('FortunaSK', 'ufo:mtyp:0i-09'): ('away_pts_totals', '{a} počet bodov (vrátane predĺženia) {x}'),
        ('FortunaSK', 'ufo:mtyp:0i-0k'): ('1h_pts_totals', 'Počet bodov v 1. polčase {x}'),
        ('NikeSK', '3126'): ('pts_totals', '{h}-{a}: Počet bodov vrátane predĺženia'),
        ('NikeSK', '3124'): ('home_pts_totals', '{h}-{a}: {h} poč.bodov vrátane predl.'),
        ('NikeSK', '3125'): ('away_pts_totals', '{h}-{a}:{a} počet bodov vrátane predĺ.'),
        ('NikeSK', '182'): ('1h_pts_totals', '1.polčas počet bodov'),
        ('Tipos', '69'): ('1h_pts_totals', '1. polčas - Počet bodov'),
        ('Tipos', '184'): ('home_pts_totals', '{h} počet bodov (vrátane predĺženia)'),
        ('Tipos', '185'): ('away_pts_totals', '{a} počet bodov (vrátane predĺženia)'),
        ('MonacoBetSK', '150'): ('pts_totals', 'Total (incl. overtime)'),
        ('MonacoBetSK', '263'): ('1h_pts_totals', '1st half - total'),
        ('MonacoBetSK', '558'): ('h2h_regtime', '1x2'),
        ('Tipos', '19'): ('h2h_regtime', 'Zápas'),
        ('NikeSK', '365'): ('h2h_regtime', 'Zápas'),
    },
    'soccer': {
        ('Tipos', '19'): ('h2h', 'Zápas'),
        ('FortunaSK', 'ufo:mtyp:00-00'): ('h2h', 'Výsledok zápasu'),
        ('Stake', '1'): ('h2h', '1x2'),
        ('TipsportSK', 'WINNER_WHOLE_MATCH'): ('h2h', 'WINNER_WHOLE_MATCH'),
        ('TipsportSK', 'WINNER_3W-1/1'): ('h2h', 'Výsledok zápasu'),
        ('MonacoBetSK', '552'): ('h2h', '1x2'),
        ('FortunaSK', 'ufo:mtyp:00-10'): ('home_totals', '{h} počet gólov {x}'),
        ('Synottip', '25'): ('totals', 'Celkový počet gólov'),
        ('Synottip', '27'): ('home_totals', 'Tím1 celkový počet gólov'),
        ('Synottip', '28'): ('away_totals', 'Tím2 celkový počet gólov'),
        ('Synottip', '69'): ('1h_totals', '1. polčas - Počet gólov'),
        ('Synottip', '89'): ('2h_totals', '2. polčas - Počet gólov'),
        ('NikeSK', '3675'): ('totals', '{h} - {a} Počet gólov'),
        ('NikeSK', '623'): ('home_totals', '{h} - {a}: {h} počet gólov'),
        ('NikeSK', '624'): ('away_totals', '{h} - {a}: {a} počet gólov hosti'),
        ('NikeSK', '507'): ('1h_totals', '{h} - {a}: 1. polčas počet gólov'),
        ('NikeSK', '508'): ('2h_totals', '{h} - {a}: 2. polčas počet gólov'),
        ('NikeSK', '4393'): ('home_1h_totals', '1.polčas počet gólov {h}'),
        ('MonacoBetSK', '610'): ('totals', 'Total'),
        ('MonacoBetSK', '616'): ('home_totals', 'Home total'),
        ('MonacoBetSK', '621'): ('away_totals', 'Away total'),
        ('MonacoBetSK', '260'): ('1h_totals', '1st half - total'),
        ('MonacoBetSK', '265'): ('home_1h_totals', '1st half - Home total'),
        ('MonacoBetSK', '301'): ('2h_totals', '2nd half - total'),
        ('Tipos', '36'): ('btts', 'Obaja dajú gól'),
        ('FortunaSK', 'ufo:mtyp:00-1c'): ('btts', 'Každý z tímov dá gól'),
        ('NikeSK', '122'): ('btts', '{h} - {a} Obaja dajú gól'),
        ('NikeSK', '169'): ('2h_btts', '{h} - {a}: Obaja dajú gól 2.pol.'),
        ('MonacoBetSK', '636'): ('btts', 'Both teams to score'),
        ('MonacoBetSK', '309'): ('2h_btts', '2nd half - both teams to score'),
    },
    'tabletennis': {
        ('NikeSK', '2782'): ('h2h', 'Víťaz zápasu'),
        ('FortunaSK', 'ufo:mtyp:0j-00'): ('h2h', 'Víťaz zápasu'),
    },
}

# PERIX: bc:sv, ID bunky aj natívny text. Len doložené smery R9.
_PERIX = {
    '150': ('over', '50445', 'Viac Celkový počet bodov s predĺžením nad'),
    '263': ('over', '50979', 'Viac Viac bodov v 1. polčase ako ponúknutý limit'),
    '610': ('over', '227', 'Bude viac gólov ako ponuknutý limit'),
    '616': ('over', '356', 'Domáci tím dá viac gólov ako ponuknutý limit'),
    '621': ('over', '358', 'Hosť dá viac gólov ako ponuknutý limit'),
    '260': ('over', '229', 'Viac gólov v 1. polčase ako ponúknuty limit'),
    '265': ('over', '372', '$h dá viac gólov ako ponuknutý limit v 1. polčase'),
    '301': ('over', '392', 'Viac gólov v 2. polčase ako ponuknutý limit'),
    '309': ('yes', '299', 'Oba tímy daju aspoň 1 gól v 2. polčase'),
    '636': ('yes', '272', 'Oba tímy daju aspoň 1 gól'),
    '552': ('home', '1', '$h vyhrá'),
    '558': ('home', '1', '$h vyhrá'),
}


def _selection(leg, sem, home, away):
    book, typ, role = leg['bookmaker'], leg['type_id'], leg['outcome']
    name = leg['selection_name'].strip()
    if book == 'MonacoBetSK':
        spec = 'NULL' if sem.line is None else f'total={sem.line}'
        if leg['market_id'] != f'{typ}:{spec}':
            return False
        return (role, leg['selection_id'], name) == _PERIX.get(typ)
    if sem.family == 'winner':
        if book == 'Tipos':
            return name == {'home': '1', 'draw': 'X', 'away': '2'}.get(role)
        if book == 'FortunaSK' or typ == 'WINNER_WHOLE_MATCH':
            return name == {'home': '1', 'draw': '0', 'away': '2'}.get(role)
        draw = {'Stake': 'Draw', 'TipsportSK': 'Remíza', 'NikeSK': 'remíza'}.get(book)
        return name == {'home': home, 'draw': draw, 'away': away}.get(role)
    if sem.family == 'btts':
        return name.lower() == {'yes': 'áno', 'no': 'nie'}.get(role)
    if sem.family == 'handicap':
        team = (home if role == 'home' else away) if book == 'NikeSK' else ('1' if role == 'home' else '2')
        return name == f"{team} {sem.line if role == 'home' else -sem.line:+}"
    if book in ('Tipos', 'Synottip'):
        return name == f"{'Nad' if role == 'over' else 'Pod'} ({sem.line})"
    return name.lower() == f"{'viac' if role == 'over' else 'menej'} ako {sem.line}"


def _proof(sport, leg):
    if not all(isinstance(leg.get(k), str) and leg[k].strip() for k in (
            'type_id', 'fixture', 'market_id', 'selection_id', 'event_name', 'market_name', 'selection_name', 'outcome')):
        return None
    rule = _RULES.get(sport, {}).get((leg['bookmaker'], leg['type_id']))
    raw = leg.get('semantics')
    if not rule or not isinstance(raw, dict) or raw.keys() != Semantics.__dataclass_fields__.keys():
        return None
    sem = Semantics(**raw)
    if sem.parts not in ((), []) or type(sem.way) is not int or sem.family not in ('winner', 'btts', 'totals', 'handicap'):
        return None
    if sem.line is not None and (type(sem.line) not in (float, int) or sem.line % 1 != 0.5):
        return None  # iba polky: žiadna rovnosť/push ani delená výplata
    if not isinstance(sem.scope, str) or not isinstance(sem.unit, (str, type(None))):
        return None
    if sem.problems():
        return None
    key, _ = engine_market(sport, sem)
    if not key or (key if sem.line is None else key.rsplit('_', 1)[0]) != rule[0]:
        return None
    teams = leg['event_name'].replace(' – ', ' - ').split(' - ')
    if len(teams) != 2 or not all(teams) or teams[0] == teams[1]:
        return None
    title = ' '.join(leg['market_name'].split()).replace(' :', ':')
    if title != rule[1].format(h=teams[0], a=teams[1], x=sem.line) or not _selection(leg, sem, *teams):
        return None
    return key, sem


def _completed(sport, market, legs):
    if not isinstance(market, str) or not market or '~' in market:
        return UNVERIFIED
    proofs = [_proof(sport, leg) for leg in legs]
    if not all(proofs):
        return UNVERIFIED
    if len(legs) == 3:
        for i, leg in enumerate(legs):
            for other in legs[:i]:
                if leg['bookmaker'] == other['bookmaker'] and (
                        leg['fixture'] != other['fixture'] or leg['market_id'] != other['market_id']
                        or leg['selection_id'] == other['selection_id']):
                    return UNVERIFIED
    key, sem = proofs[0]
    if any(other != key for other, _ in proofs):
        return INCOMPATIBLE  # dva doložené odlišné významy na jednom jednoduchom trhu
    roles = ('home', 'draw', 'away') if sem.way == 3 else ('home', 'away')
    if sem.family == 'totals':
        roles = ('over', 'under')
    elif sem.family == 'btts':
        roles = ('yes', 'no')
    if key != market or len(legs) != len(roles) or {leg['outcome'] for leg in legs} != set(roles):
        return UNVERIFIED
    return VERIFIED


def settlement_tiers(sport: str, market: str, legs) -> dict[str, str]:
    """Diagnostika R11 ArbSearch._record; nemení celkový settlement ani signoff."""
    result = {'completed': UNVERIFIED, 'postponement': UNVERIFIED}
    if not isinstance(legs, (list, tuple)) or len(legs) not in (2, 3) or not isinstance(sport, str):
        return result
    if sport not in _RULES and sport != 'volleyball':
        return result
    windows = set()
    books = set()
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get('bookmaker'), str):
            return result
        book = leg['bookmaker']
        if book not in _BOOKS or leg.get('source') != ('prematch-cdp' if book == 'TipsportSK' else 'prematch'):
            return result
        family, window = _BOOKS[book]
        if leg.get('family') != family or (book == 'Stake' and sport not in ('soccer', 'volleyball')):
            return result
        books.add(book)
        if window:
            windows.add(window)
    if len(books) < 2:
        return result
    if sport != 'tabletennis' and len(windows) > 1:
        result['postponement'] = 'different'
    result['completed'] = _completed(sport, market, legs)
    return result

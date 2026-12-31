"""R43: natívne overenie dohraného zápasu; odklad evidujeme samostatne.

Predpoklad: totožný zápas v pôvodnom formáte a poradí, platné stávky.
Dôkaz: oficiálne herné plány citované v repozitári (`surebet/settlement_rules.py`,
`surebet/bookmakers/*/mapping.py`, `surebet/bookmakers/monacobet/INTEGRATION.md`,
`docs/`) + uložené natívne fixtures (`surebet/*/fixtures/`). Neznámy typ sa nededí
z rodiny trhu ani od inej stávkovky. Výnimky (skreč, golden set, zmena formátu,
prerušenie, odklad) nemožno preniesť z pravidiel riadneho dohrania.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re

from .arbitrage import axis_dim, covers, leg_interval
from .ingestion.contract import Semantics, interval_role
from .ingestion.semantics import SPORTS, engine_market
from .markets import combo_outcomes, combo_parts, parse, role_interval, swapped_key, swapped_outcome
from .settlement import INCOMPATIBLE, UNVERIFIED, VERIFIED
from .settlement_profiles import (COMPLETED_SOURCES, POSTPONEMENT, SIGNOFFS,
                                  TIPOS_GOAL_AH, TIPOS_HANDBALL_TEAM, postponement_status)


@dataclass(frozen=True, slots=True)
class TierRule:
    """Dôkaz natívnej identity; explicitný rozsah z ponuky podľa SIGNOFF platí iba pre dohranie."""
    title: str       # presná natívna šablóna `market_name` ({h}, {a}, {x}, {x:+})
    citation: str    # presný článok oficiálneho herného plánu + cesta v repozitári + fixture


# Druhú položku používa aj prioritizácia; nie je to dôkaz zhody celého profilu.
_BOOKS = {
    book: (family, POSTPONEMENT[family].window)
    for book, family in (
        ('FortunaSK', 'Fortuna'), ('Tipos', 'Tipos'), ('NikeSK', 'Nike'),
        ('MonacoBetSK', 'PERIX'), ('TipsportSK', 'Tipsport'), ('Synottip', 'Synottip'),
    )
}
_BOOKS['Stake'] = ('Stake', '48h')

# Citácie oficiálnych herných plánov v repozitári (bez externého hádania):
_C_FORT_RT = (
    "HP FORTUNA SK (ÚRHH 000884/2025) §15.2, §14.11 "
    "[surebet/settlement_rules.py:39-43; surebet/bookmakers/fortuna/mapping.py:85-91]"
)
_C_FORT_HC = (
    "HP FORTUNA SK (ÚRHH 000884/2025) §15.2, §14.11, §14.14 "
    "[surebet/settlement_rules.py:39-43; surebet/bookmakers/fortuna/mapping.py:85-91]"
)
_C_FORT_OT = (
    "HP FORTUNA SK §15.2 RT; §14.11, §14.14 a §15.3 nedokladajú výnimku OT [docs/settlement/fortuna.md] "
    "[surebet/bookmakers/fortuna/mapping.py:401-416; surebet/settlement_tiers.py R12]"
)
_C_NIKE_RT = (
    "HP Niké (ÚRHH 000836/2026 / HP-KS 1.7.2025) §8.2.1-2, §15.1 "
    "[surebet/bookmakers/nike/mapping.py:34-92,95-217; fixtures/prematch*.json.gz]"
)
_C_NIKE_HC = (
    "HP Niké (ÚRHH 000836/2026 / HP-KS 1.7.2025) §14.3, §15.1 "
    "[surebet/bookmakers/nike/mapping.py:71,98,129,196; fixtures/prematch*.json.gz]"
)
_C_NIKE_OT = (
    "HP Niké (ÚRHH 000836/2026) §14 bod 6 s. 34 výslovná OT ponuka "
    "[surebet/bookmakers/nike/mapping.py:173-176; fixtures/prematch-extra.json.gz]"
)
_C_NIKE_OT_HC = (
    "HP Niké (ÚRHH 000836/2026) §14 body 3 a 6 s. 34 výslovná OT ponuka "
    "[surebet/bookmakers/nike/mapping.py:98,175; surebet/bookmakers/nike/fixtures/prematch-extra.json.gz]"
)
_C_NIKE_DNB = (
    "HP Niké (ÚRHH 000836/2026 / HP-KS 1.7.2025) §14 bod 10 (remíza kurz 1,00), §15.1 "
    "[surebet/bookmakers/nike/mapping.py:62-64,77-79,146; fixtures/prematch*.json.gz]"
)
_C_NIKE_SET = (
    "HP Niké (ÚRHH 000836/2026) §15.1 (bez predĺženia/zlatého setu v 1.-3. sete) "
    "[surebet/bookmakers/nike/mapping.py:112-116,155-157,210-216; fixtures/prematch-extra.json.gz]"
)
_C_TIPOS_RT = (
    "HP TIPOS (ÚRHH 000350/2026 + dod. 000632/2026) čl. 11/6, čl. 11/e,h, čl. 14/2a, 14/7 "
    "[surebet/settlement_rules.py:44-49; surebet/bookmakers/tipos/mapping.py:44-51; fixtures/events_*.json.gz]"
)
_C_TIPOS_EH = (
    "HP TIPOS (ÚRHH 000350/2026 + dod. 000632/2026) čl. 11 písm. c (3-way EH), čl. 11 písm. e, čl. 14/2a, 14/7 "
    "[surebet/settlement_rules.py:44-49; surebet/bookmakers/tipos/mapping.py:50-51,96-98,236-240; "
    "surebet/bookmakers/tipos/fixtures/events_28.json.gz]"
)
_C_TIPOS_INT = (
    "HP TIPOS (ÚRHH 000350/2026 + dod. 000632/2026) čl. 11/8/a, čl. 11/8/h, čl. 11 písm. e, čl. 14/2a, 14/7 "
    "[surebet/bookmakers/tipos/mapping.py:63-72,361-371; fixtures/events_*.json.gz]"
)
_C_TIPOS_OT = (
    "HP TIPOS (ÚRHH 000350/2026 + dod. 000632/2026) čl. 11/6, 14/2a, 14/7 výslovná OT ponuka [docs/settlement/tipos.md] "
    "[surebet/bookmakers/tipos/mapping.py:52,270-275; fixtures/events_5.json.gz]"
)
_C_TIPOS_SET = (
    "HP TIPOS (ÚRHH 000350/2026) čl. 11 (dva výsledky / časť písm. e), čl. 14 písm. b "
    "[surebet/bookmakers/tipos/mapping.py:47,50,54; fixtures/events_{2,41,43}.json.gz]"
)
_C_SYNOT_RT = (
    "HP SYNOTtip 2026 (č. 000347/2026) čl. 15.2, čl. 8 písm. I.d "
    "[surebet/bookmakers/synottip/mapping.py:42-59,102-153; fixtures/*.json.gz]"
)
_C_SYNOT_HC = (
    "HP SYNOTtip 2026 (č. 000347/2026) čl. 14.16, čl. 15.2, čl. 8 písm. I.d "
    "[surebet/bookmakers/synottip/mapping.py:42-45,104,125-127,141,151; fixtures/*.json.gz]"
)
_C_SYNOT_2W = (
    "HP SYNOTtip 2026 (č. 000347/2026) čl. 8 písm. I.a, čl. 15.2 "
    "[surebet/bookmakers/synottip/mapping.py:48,154,157; fixtures/probe_ext_3993929.json.gz]"
)
_C_PERIX_RT = (
    "HP PERIX (000249/2026 + dod. 1, 2) čl. 2.1.10 (pôv. 2.1.8), čl. 7 bod 3, čl. 7.1 (xii) [docs/settlement/monacobet.md] "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:51-56; mapping.py:12-113; fixtures/{detail,indoor,overview,labels}.json]"
)
_C_PERIX_HC = (
    "HP PERIX (ÚRHH 2026 + dod. č. 2) čl. 7 bod 3, čl. 7.1 (xii), (xv) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:54; mapping.py:12-13,58-59; fixtures/{detail,labels}.json]"
)
_C_PERIX_OT = (
    "HP PERIX čl. 7 bod 3 RT, bez výnimky OT pre súčty bodov [docs/settlement/monacobet.md] "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:56; mapping.py:61,83-94; fixtures/{indoor,labels}.json]"
)
_C_PERIX_OT_HC = (
    "HP PERIX čl. 7 bod 3 RT, čl. 7.1 (xii), (xv) bez výnimky OT pre handicap [docs/settlement/monacobet.md] "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:54,56; surebet/bookmakers/monacobet/mapping.py:14-15,63]"
)
_C_PERIX_VB_SET = (
    "HP PERIX (000249/2026 + dod. 1, 2) čl. 2.1.10 (pôv. 2.1.8), čl. 7 (1.-3. set bez zlatého setu) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:57; "
    "surebet/bookmakers/monacobet/fixtures/indoor.json; surebet/bookmakers/monacobet/fixtures/labels.json]"
)
_C_PERIX_TT = (
    "HP PERIX (000249/2026 + dod. 1, 2) čl. 2.1.10 (pôv. 2.1.8), čl. 7 (stolný tenis bez pevného času) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:57; mapping.py:120-125; fixtures/{overview,labels}.json]"
)
_C_TIPS_RT = (
    "HP Tipsport SK §15.2 (riadny čas, 3-cestný výsledok 1/0/2) "
    "[surebet/settlement_tiers.py R12; surebet/bookmakers/tipsport/mapping.py:98-100,198-199; cdp_source.py:867]"
)
_C_TIPS_RT_TOTALS = (
    "HP Tipsport SK 000697/2025 §14.12, §15.2–4 (riadny čas, iba dvojica z detailu) "
    "[docs/SETTLEMENT_COVERAGE_LEDGER.md; surebet/bookmakers/tipsport/fixtures/replay/detail_control_8485447.trim.json]"
)
_C_NIKE_RANGE = (
    "HP Niké 000836/2026 §14.2, §15.1 (celkový počet gólov v riadnom čase) "
    "[docs/SETTLEMENT_COVERAGE_LEDGER.md; surebet/bookmakers/nike/fixtures/prematch.json.gz]"
)
_C_STAKE_SOCCER = (
    "Stake Soccer 1x2 R12 overené (iné športy/trhy Stake ostávajú neoverené) "
    "[surebet/settlement_tiers.py R12; surebet/bookmakers/stake/mapping.py:15,68-69,91]"
)

# ZÁMERNÉ VYLÚČENIA (ostávajú UNVERIFIED, nikdy sa nepropagujú):
# - Štvrťové čiary; celé okrem futbalového schodu TIPOS 24 doma proti polke Niké 458.
# - TIPOS 11/8/d: domáci +0,5 vrátane možnej polovičnej výplaty bodového handicapu.
# - Basketbal 2. polčas / 4. štvrtina: neisté započítanie predĺženia.
# - Tenis: rovnaké počítanie TB nestačí pri nejasnej výplate za nenastúpenie.
_C_NATIVE = 'HP + SIGNOFF dohrania [docs/settlement/sk_6books_rules_evidence.md: R43]'
_RULES: dict[str, dict[tuple[str, str, str], TierRule]] = {
    'handball': {
        ('TipsportSK', 'WINNER_3W-1/2', '1h_dc'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0y-0c', '1h_h2h'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('TipsportSK', 'WINNER_3W-1/2', '1h_h2h'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0y-0g', '1h_totals'): TierRule('Počet gólov v 1. poločase {x}', _C_NATIVE),
        ('TipsportSK', 'ASIAN_TOTAL-1/2', '1h_totals'): TierRule('Počet gólov v 1. polčase', _C_NATIVE),
        ('TipsportSK', 'TOTAL_PARTICIPANT-1/1', 'away_rt_totals'): TierRule('Počet gólov tímu v zápase', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0y-01', 'dc'): TierRule('Výsledok zápasu - dvojtip', _C_NATIVE),
        ('TipsportSK', 'WINNER_3W-1/1', 'dc'): TierRule('Výsledok zápasu', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0y-00', 'h2h_regtime'): TierRule('Výsledok zápasu', _C_NATIVE),
        ('TipsportSK', 'TOTAL_PARTICIPANT-1/1', 'home_rt_totals'): TierRule('Počet gólov tímu v zápase', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_HOME-1/1', 'rt_ah'): TierRule('Handicap v zápase', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_AWAY-1/1', 'rt_ah'): TierRule('Handicap v zápase', _C_NATIVE),
        ('TipsportSK', 'ASIAN_TOTAL-1/1', 'rt_totals'): TierRule('Počet gólov v zápase', _C_NATIVE),
        # --- h2h_regtime (60 min 1X2) ---
        ('Tipos', '19', 'h2h_regtime'): TierRule('Zápas', _C_TIPOS_RT),
        ('NikeSK', '364', 'h2h_regtime'): TierRule('Zápas', _C_NIKE_RT),
        ('TipsportSK', 'WINNER_3W-1/1', 'h2h_regtime'): TierRule('Výsledok zápasu', _C_TIPS_RT),
        ('TipsportSK', 'WINNER_WHOLE_MATCH', 'h2h_regtime'): TierRule('WINNER_WHOLE_MATCH', _C_TIPS_RT),
        ('MonacoBetSK', '563', 'h2h_regtime'): TierRule('1x2', _C_PERIX_RT),
        ('Synottip', '19', 'h2h_regtime'): TierRule('Zápas', _C_SYNOT_RT),
        # --- 1h_h2h / 2h_h2h ---
        ('Tipos', '64', '1h_h2h'): TierRule('1. polčas', _C_TIPOS_RT),
        ('NikeSK', '200', '1h_h2h'): TierRule('1.polčas', _C_NIKE_RT),
        ('MonacoBetSK', '686', '1h_h2h'): TierRule('1st half - 1x2', _C_PERIX_RT),
        ('Tipos', '81', '2h_h2h'): TierRule('2. polčas', _C_TIPOS_RT),
        ('NikeSK', '201', '2h_h2h'): TierRule('2.polčas', _C_NIKE_RT),
        # --- rt_totals / home_rt_totals / away_rt_totals / 1h_totals (.5 len) ---
        ('Tipos', '27', 'home_rt_totals'): TierRule('{h} celkový počet gólov', TIPOS_HANDBALL_TEAM),
        ('Tipos', '28', 'away_rt_totals'): TierRule('{a} celkový počet gólov', TIPOS_HANDBALL_TEAM),
        ('Tipos', '25', 'rt_totals'): TierRule('Celkový počet gólov', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:0y-05', 'rt_totals'): TierRule('Počet gólov v zápase {x}', _C_FORT_RT),
        ('NikeSK', '205', 'rt_totals'): TierRule('{h} - {a}: Počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '615', 'rt_totals'): TierRule('Total', _C_PERIX_RT),
        ('Synottip', '25', 'rt_totals'): TierRule('Celkový počet gólov', _C_SYNOT_RT),
        ('FortunaSK', 'ufo:mtyp:0y-06', 'home_rt_totals'): TierRule('{h} počet gólov v zápase {x}', _C_FORT_RT),
        ('NikeSK', '209', 'home_rt_totals'): TierRule('{h} - {a}: {h} počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '620', 'home_rt_totals'): TierRule('Home total', _C_PERIX_RT),
        ('FortunaSK', 'ufo:mtyp:0y-07', 'away_rt_totals'): TierRule('{a} počet gólov v zápase {x}', _C_FORT_RT),
        ('NikeSK', '210', 'away_rt_totals'): TierRule('{h} - {a}: {a} počet gólov hosti', _C_NIKE_RT),
        ('MonacoBetSK', '751', 'away_rt_totals'): TierRule('Away total', _C_PERIX_RT),
        ('Tipos', '69', '1h_totals'): TierRule('1. polčas - Počet gólov', _C_TIPOS_RT),
        ('NikeSK', '206', '1h_totals'): TierRule('Počet gólov 1.p.', _C_NIKE_RT),
        # --- rt_ah (.5 len) ---
        ('Tipos', '24', 'rt_ah'): TierRule('Handicap', TIPOS_GOAL_AH),
        ('NikeSK', '409', 'rt_ah'): TierRule('Handicap', _C_NIKE_HC),
        ('FortunaSK', 'ufo:mtyp:0y-04', 'rt_ah'): TierRule('Handicap v zápase {x}', _C_FORT_HC),
        ('Synottip', '24', 'rt_ah'): TierRule('Handicap', _C_SYNOT_HC),
        # --- dc / 1h_dc / 2h_dc (krížové trhy; bez Fortuny/Synottipu/Tipsportu/Staku) ---
        ('Tipos', '20', 'dc'): TierRule('Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '364', 'dc'): TierRule('Zápas – dvojtip', _C_NIKE_RT),
        ('MonacoBetSK', '586', 'dc'): TierRule('Double chance', _C_PERIX_RT),
        ('Tipos', '66', '1h_dc'): TierRule('1. polčas - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '200', '1h_dc'): TierRule('1.polčas – dvojtip', _C_NIKE_RT),
        ('Tipos', '82', '2h_dc'): TierRule('2. polčas - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '201', '2h_dc'): TierRule('2.polčas – dvojtip', _C_NIKE_RT),
        # --- x:h2h_regtime&rt_totals (60 min, .5 len) ---
        ('Tipos', '44', 'x:h2h_regtime&rt_totals'): TierRule(
            '1x2 a celkový počet gólov',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:398; surebet/bookmakers/tipos/fixtures/events_54.json.gz"),
        ('MonacoBetSK', '653', 'x:h2h_regtime&rt_totals'): TierRule(
            '1x2 & total',
            f"{_C_PERIX_RT}; surebet/bookmakers/monacobet/fixtures/indoor.json; surebet/bookmakers/monacobet/fixtures/labels.json"),
    },
    'basketball': {
        ('FortunaSK', 'ufo:mtyp:0i-0h', '1h_h2h'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('TipsportSK', 'WINNER_3W-1/2', '1h_h2h'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('Synottip', '68', '1h_pts_ah'): TierRule('1. polčas - Handicap', _C_NATIVE),
        ('Tipos', '68', '1h_pts_ah'): TierRule('1. polčas - Handicap', _C_NATIVE),
        ('Synottip', '69', '1h_pts_totals'): TierRule('1. polčas - Počet bodov', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-0m', 'away_1h_pts_totals'): TierRule('{a} počet bodov v 1. polčase {x}', _C_NATIVE),
        ('Synottip', '71', 'away_1h_pts_totals'): TierRule('1. polčas - Tím2 počet bodov', _C_NATIVE),
        ('Synottip', '185', 'away_pts_totals'): TierRule('{a} počet bodov (vrátane predĺženia)', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-0p', 'away_q1_pts_totals'): TierRule('{a} počet bodov v 1. štvrtine {x}', _C_NATIVE),
        ('MonacoBetSK', '872', 'away_q1_pts_totals'): TierRule('{!quarternr} quarter - Away total', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-04', 'h2h'): TierRule('Víťaz zápasu (vrátane predĺženia)', _C_NATIVE),
        ('MonacoBetSK', '140', 'h2h'): TierRule('Winner (incl. overtime)', _C_NATIVE),
        ('NikeSK', '172', 'h2h'): TierRule('Víťaz zápasu do rozhodnutia', _C_NATIVE),
        ('Synottip', '13', 'h2h'): TierRule('Víťaz (vrátane predĺženia)', _C_NATIVE),
        ('Tipos', '13', 'h2h'): TierRule('Víťaz (vrátane predĺženia)', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-0l', 'home_1h_pts_totals'): TierRule('{h} počet bodov v 1. polčase {x}', _C_NATIVE),
        ('Synottip', '70', 'home_1h_pts_totals'): TierRule('1. polčas - Tím1 počet bodov', _C_NATIVE),
        ('Synottip', '184', 'home_pts_totals'): TierRule('{h} počet bodov (vrátane predĺženia)', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-0o', 'home_q1_pts_totals'): TierRule('{h} počet bodov v 1. štvrtine {x}', _C_NATIVE),
        ('MonacoBetSK', '871', 'home_q1_pts_totals'): TierRule('{!quarternr} quarter - Home total', _C_NATIVE),
        ('Synottip', '182', 'pts_ah'): TierRule('Handicap (vrátane predĺženia)', _C_NATIVE),
        ('Tipos', '182', 'pts_ah'): TierRule('Handicap (vrátane predĺženia)', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_HOME-1/0', 'pts_ah'): TierRule('Handicap v zápase vrátane predĺženia', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_AWAY-1/0', 'pts_ah'): TierRule('Handicap v zápase vrátane predĺženia', _C_NATIVE),
        ('Synottip', '183', 'pts_totals'): TierRule('Počet bodov (vrátane predĺženia)', _C_NATIVE),
        ('Synottip', '189', 'q1_pts_ah'): TierRule('1. štvrtina - Handicap', _C_NATIVE),
        ('Tipos', '189', 'q1_pts_ah'): TierRule('1. štvrtina - Handicap', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0i-0c', 'q1_pts_totals'): TierRule('Počet bodov v 1. štvrtine {x}', _C_NATIVE),
        ('MonacoBetSK', '378', 'q1_pts_totals'): TierRule('{!quarternr} quarter - total', _C_NATIVE),
        ('Synottip', '243', 'q1_pts_totals'): TierRule('1. štvrtina - Počet bodov', _C_NATIVE),
        ('MonacoBetSK', '378', 'q2_pts_totals'): TierRule('{!quarternr} quarter - total', _C_NATIVE),
        ('Synottip', '244', 'q2_pts_totals'): TierRule('2. štvrtina - Počet bodov', _C_NATIVE),
        ('MonacoBetSK', '378', 'q3_pts_totals'): TierRule('{!quarternr} quarter - total', _C_NATIVE),
        ('Synottip', '245', 'q3_pts_totals'): TierRule('3. štvrtina - Počet bodov', _C_NATIVE),
        # --- h2h_regtime (riadny čas 1X2) ---
        ('MonacoBetSK', '558', 'h2h_regtime'): TierRule('1x2', _C_PERIX_RT),
        ('Tipos', '19', 'h2h_regtime'): TierRule('Zápas', _C_TIPOS_RT),
        ('NikeSK', '365', 'h2h_regtime'): TierRule('Zápas', _C_NIKE_RT),
        ('FortunaSK', 'ufo:mtyp:0i-00', 'h2h_regtime'): TierRule(
            'Výsledok zápasu', f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:402,558"),
        ('Synottip', '19', 'h2h_regtime'): TierRule('Zápas', _C_SYNOT_RT),
        ('TipsportSK', 'WINNER_3W-1/1', 'h2h_regtime'): TierRule('Výsledok zápasu', _C_TIPS_RT),
        ('TipsportSK', 'WINNER_WHOLE_MATCH', 'h2h_regtime'): TierRule('WINNER_WHOLE_MATCH', _C_TIPS_RT),
        # --- 1h_h2h / q1_h2h / q2_h2h / q3_h2h (bez 2h/q4 pre neisté OT) ---
        ('Tipos', '64', '1h_h2h'): TierRule('1. polčas', _C_TIPOS_RT),
        ('NikeSK', '173', '1h_h2h'): TierRule('1.polčas', _C_NIKE_RT),
        ('MonacoBetSK', '684', '1h_h2h'): TierRule('1st half - 1x2', _C_PERIX_RT),
        ('Tipos', '187', 'q1_h2h'): TierRule('1. štvrtina', _C_TIPOS_RT),
        ('NikeSK', '175', 'q1_h2h'): TierRule('1.štvrtina', _C_NIKE_RT),
        ('Tipos', '187', 'q2_h2h'): TierRule('2. štvrtina', _C_TIPOS_RT),
        ('NikeSK', '176', 'q2_h2h'): TierRule('2.štvrtina', _C_NIKE_RT),
        ('Tipos', '187', 'q3_h2h'): TierRule('3. štvrtina', _C_TIPOS_RT),
        ('NikeSK', '177', 'q3_h2h'): TierRule('3.štvrtina', _C_NIKE_RT),
        # --- pts_totals / home_pts_totals / away_pts_totals (výslovné OT, .5 len) ---
        ('FortunaSK', 'ufo:mtyp:0i-07', 'pts_totals'): TierRule('Počet bodov (vrátane predĺženia) {x}', _C_FORT_OT),
        ('NikeSK', '3126', 'pts_totals'): TierRule('{h}-{a}: Počet bodov vrátane predĺženia', _C_NIKE_OT),
        ('MonacoBetSK', '150', 'pts_totals'): TierRule('Total (incl. overtime)', _C_PERIX_OT),
        ('Tipos', '183', 'pts_totals'): TierRule('Počet bodov (vrátane predĺženia)', _C_TIPOS_OT),
        ('FortunaSK', 'ufo:mtyp:0i-08', 'home_pts_totals'): TierRule('{h} počet bodov (vrátane predĺženia) {x}', _C_FORT_OT),
        ('NikeSK', '3124', 'home_pts_totals'): TierRule('{h}-{a}: {h} poč.bodov vrátane predl.', _C_NIKE_OT),
        ('Tipos', '184', 'home_pts_totals'): TierRule('{h} počet bodov (vrátane predĺženia)', _C_TIPOS_OT),
        ('MonacoBetSK', '362', 'home_pts_totals'): TierRule('Home total (incl. overtime)', _C_PERIX_OT),
        ('FortunaSK', 'ufo:mtyp:0i-09', 'away_pts_totals'): TierRule('{a} počet bodov (vrátane predĺženia) {x}', _C_FORT_OT),
        ('NikeSK', '3125', 'away_pts_totals'): TierRule('{h}-{a}:{a} počet bodov vrátane predĺ.', _C_NIKE_OT),
        ('Tipos', '185', 'away_pts_totals'): TierRule('{a} počet bodov (vrátane predĺženia)', _C_TIPOS_OT),
        ('MonacoBetSK', '364', 'away_pts_totals'): TierRule('Away total (incl. overtime)', _C_PERIX_OT),
        # --- 1h_pts_totals / home_1h_pts_totals / away_1h_pts_totals (.5 len) ---
        ('FortunaSK', 'ufo:mtyp:0i-0k', '1h_pts_totals'): TierRule('Počet bodov v 1. polčase {x}', _C_FORT_RT),
        ('NikeSK', '182', '1h_pts_totals'): TierRule('1.polčas počet bodov', _C_NIKE_RT),
        ('Tipos', '69', '1h_pts_totals'): TierRule('1. polčas - Počet bodov', _C_TIPOS_RT),
        ('MonacoBetSK', '263', '1h_pts_totals'): TierRule('1st half - total', _C_PERIX_RT),
        ('Tipos', '70', 'home_1h_pts_totals'): TierRule('1. polčas - Tím1 počet bodov', _C_TIPOS_RT),
        ('MonacoBetSK', '268', 'home_1h_pts_totals'): TierRule('1st half - Home total', _C_PERIX_RT),
        ('Tipos', '71', 'away_1h_pts_totals'): TierRule('1. polčas - Tím2 počet bodov', _C_TIPOS_RT),
        ('MonacoBetSK', '273', 'away_1h_pts_totals'): TierRule('1st half - Away total', _C_PERIX_RT),
        # --- q1/q2/q3 pts_totals + home/away q1 (.5 len; bez q4) ---
        ('Tipos', '243', 'q1_pts_totals'): TierRule('1. štvrtina - Počet bodov', _C_TIPOS_RT),
        ('NikeSK', '419', 'q1_pts_totals'): TierRule('1.štvrtina počet bodov', _C_NIKE_RT),
        ('Tipos', '244', 'q2_pts_totals'): TierRule('2. štvrtina - Počet bodov', _C_TIPOS_RT),
        ('NikeSK', '420', 'q2_pts_totals'): TierRule('Body v 2.štvrt.', _C_NIKE_RT),
        ('Tipos', '245', 'q3_pts_totals'): TierRule('3. štvrtina - Počet bodov', _C_TIPOS_RT),
        ('NikeSK', '421', 'q3_pts_totals'): TierRule('Body v 3.štvrt.', _C_NIKE_RT),
        ('Tipos', '194', 'home_q1_pts_totals'): TierRule('1. štvrtina - {h} počet bodov', _C_TIPOS_RT),
        ('NikeSK', '10326', 'home_q1_pts_totals'): TierRule('1. štvrtina {h} počet bodov', _C_NIKE_RT),
        ('Tipos', '195', 'away_q1_pts_totals'): TierRule('1. štvrtina - {a} počet bodov', _C_TIPOS_RT),
        ('NikeSK', '10327', 'away_q1_pts_totals'): TierRule('1. štvrtina {a} počet bodov', _C_NIKE_RT),
        # --- pts_ah (výslovné OT, .5 len; TIPOS len hostia) ---
        ('FortunaSK', 'ufo:mtyp:0i-06', 'pts_ah'): TierRule(
            'Handicap (vrátane predĺženia) {x}',
            f"{_C_FORT_HC}; {_C_FORT_OT}; surebet/bookmakers/fortuna/mapping.py:413-415"),
        ('NikeSK', '3127', 'pts_ah'): TierRule('{h}-{a} Handicap vrátane predĺženia', _C_NIKE_OT_HC),
        ('MonacoBetSK', '146', 'pts_ah'): TierRule('Handicap (incl. overtime)', _C_PERIX_OT_HC),
        # --- 1h_pts_ah / q1_pts_ah (riadny čas, .5 len; bez 2h/q4) ---
        ('FortunaSK', 'ufo:mtyp:0i-0j', '1h_pts_ah'): TierRule(
            'Handicap v 1. polčase', f"{_C_FORT_HC}; surebet/bookmakers/fortuna/mapping.py:428-429"),
        ('NikeSK', '10322', '1h_pts_ah'): TierRule('1.polčas handicap', _C_NIKE_HC),
        ('FortunaSK', 'ufo:mtyp:0i-1b', 'q1_pts_ah'): TierRule(
            'Handicap v 1. štvrtine', f"{_C_FORT_HC}; surebet/bookmakers/fortuna/mapping.py:441-442"),
        ('NikeSK', '10325', 'q1_pts_ah'): TierRule('1.štvrtina handicap', _C_NIKE_HC),
    },
    'icehockey': {
        ('Tipos', '28', 'away_rt_totals'): TierRule('{a} celkový počet gólov', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0w-01', 'dc'): TierRule('Výsledok zápasu - dvojtip', _C_NATIVE),
        ('TipsportSK', 'WINNER_3W-1/1', 'dc'): TierRule('Výsledok zápasu', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0w-0d', 'h2h'): TierRule('Víťaz zápasu do rozhodnutia', _C_NATIVE),
        ('NikeSK', '324', 'h2h'): TierRule('Víťaz zápasu do rozhodnutia', _C_NATIVE),
        ('Synottip', '100', 'h2h'): TierRule('Víťaz (vrátane predĺženia a nájazdov)', _C_NATIVE),
        ('Tipos', '100', 'h2h'): TierRule('Víťaz (vrátane predĺženia a nájazdov)', _C_NATIVE),
        ('Tipos', '27', 'home_rt_totals'): TierRule('{h} celkový počet gólov', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0w-0f', 'totals'): TierRule('Počet gólov do rozhodnutia {x}', _C_NATIVE),
        ('Tipos', '102', 'totals'): TierRule('Počet gólov (vrátane predĺženia a nájazdov)', _C_NATIVE),
        # --- h2h_regtime (60 min 1X2; bez OT/SO!) ---
        ('FortunaSK', 'ufo:mtyp:0w-00', 'h2h_regtime'): TierRule(
            'Výsledok zápasu', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '363', 'h2h_regtime'): TierRule('Zápas', _C_NIKE_RT),
        ('Tipos', '19', 'h2h_regtime'): TierRule('Zápas', _C_TIPOS_RT),
        ('Synottip', '19', 'h2h_regtime'): TierRule('Zápas', _C_SYNOT_RT),
        ('MonacoBetSK', '562', 'h2h_regtime'): TierRule('1x2', _C_PERIX_RT),
        ('TipsportSK', 'WINNER_3W-1/1', 'h2h_regtime'): TierRule('Výsledok zápasu', _C_TIPS_RT),
        ('TipsportSK', 'WINNER_WHOLE_MATCH', 'h2h_regtime'): TierRule('WINNER_WHOLE_MATCH', _C_TIPS_RT),
        # --- rt_totals / home_rt_totals / away_rt_totals (60 min, .5 len; bez TIPOS 27/28) ---
        ('FortunaSK', 'ufo:mtyp:0w-05', 'rt_totals'): TierRule(
            'Počet gólov v zápase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '4135', 'rt_totals'): TierRule('{h} - {a} Počet gólov', _C_NIKE_RT),
        ('Tipos', '25', 'rt_totals'): TierRule('Celkový počet gólov', _C_TIPOS_RT),
        ('Synottip', '25', 'rt_totals'): TierRule('Celkový počet gólov', _C_SYNOT_RT),
        ('MonacoBetSK', '614', 'rt_totals'): TierRule('Total', _C_PERIX_RT),
        ('FortunaSK', 'ufo:mtyp:0w-06', 'home_rt_totals'): TierRule(
            '{h}: počet gólov v zápase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '621', 'home_rt_totals'): TierRule('{h} - {a}: {h} počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '619', 'home_rt_totals'): TierRule('Home total', _C_PERIX_RT),
        ('Synottip', '27', 'home_rt_totals'): TierRule(
            'Tím1 celkový počet gólov', f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/fixtures/probe_ext_3906268.json.gz"),
        ('FortunaSK', 'ufo:mtyp:0w-08', 'away_rt_totals'): TierRule(
            '{a} počet gólov v zápase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '622', 'away_rt_totals'): TierRule('{h} - {a}: {a} počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '624', 'away_rt_totals'): TierRule('Away total', _C_PERIX_RT),
        ('Synottip', '28', 'away_rt_totals'): TierRule(
            'Tím2 celkový počet gólov', f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/fixtures/probe_ext_3906268.json.gz"),
        # --- rt_ah (60 min, .5 len) ---
        ('Tipos', '24', 'rt_ah'): TierRule('Handicap', TIPOS_GOAL_AH),
        ('FortunaSK', 'ufo:mtyp:0w-04', 'rt_ah'): TierRule(
            'Handicap v zápase {x}', f"{_C_FORT_HC}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '459', 'rt_ah'): TierRule('Handicap', _C_NIKE_HC),
        ('Synottip', '24', 'rt_ah'): TierRule('Handicap', _C_SYNOT_HC),
        # --- rt_btts (60 min) ---
        ('FortunaSK', 'ufo:mtyp:0w-0b', 'rt_btts'): TierRule(
            'Každý z tímov dá gól', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '654', 'rt_btts'): TierRule('{h} - {a}: Kaźdý z tímov strelí aspoň jeden gól', _C_NIKE_RT),
        ('Tipos', '36', 'rt_btts'): TierRule('Obaja dajú gól', _C_TIPOS_RT),
        # --- p1/p2/p3 h2h ---
        ('FortunaSK', 'ufo:mtyp:0w-0j', 'p1_h2h'): TierRule(
            'Výsledok 1. tretiny', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '383', 'p1_h2h'): TierRule('1.tretina', _C_NIKE_RT),
        ('Tipos', '105', 'p1_h2h'): TierRule('1. tretina', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0j', 'p2_h2h'): TierRule(
            'Výsledok 2. tretiny', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '384', 'p2_h2h'): TierRule('2.tretina', _C_NIKE_RT),
        ('Tipos', '105', 'p2_h2h'): TierRule('2. tretina', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0j', 'p3_h2h'): TierRule(
            'Výsledok 3. tretiny', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '385', 'p3_h2h'): TierRule('3.tretina', _C_NIKE_RT),
        ('Tipos', '105', 'p3_h2h'): TierRule('3. tretina', _C_TIPOS_RT),
        # --- p1/p2/p3 totals (.5 len) ---
        ('FortunaSK', 'ufo:mtyp:0w-0l', 'p1_totals'): TierRule(
            'Počet gólov v 1. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '389', 'p1_totals'): TierRule('{h}-{a} Góly 1.tretina', _C_NIKE_RT),
        ('Tipos', '107', 'p1_totals'): TierRule('1. tretina - Počet gólov', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0l', 'p2_totals'): TierRule(
            'Počet gólov v 2. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '390', 'p2_totals'): TierRule('Počet gólov v 2.tretine', _C_NIKE_RT),
        ('Tipos', '108', 'p2_totals'): TierRule('2. tretina - Počet gólov', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0l', 'p3_totals'): TierRule(
            'Počet gólov v 3. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '391', 'p3_totals'): TierRule('Počet gólov v 3.tretine', _C_NIKE_RT),
        ('Tipos', '109', 'p3_totals'): TierRule('3. tretina - Počet gólov', _C_TIPOS_RT),
        # --- home/away p1/p2 totals (.5 len; bez TIPOS 430..442 pre 14/7a) ---
        ('FortunaSK', 'ufo:mtyp:0w-0m', 'home_p1_totals'): TierRule(
            '{h}: počet gólov 1. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '10548', 'home_p1_totals'): TierRule('{h} počet gólov 1.tretina', _C_NIKE_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0n', 'away_p1_totals'): TierRule(
            '{a}: počet gólov 1. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '10549', 'away_p1_totals'): TierRule('{a} počet gólov 1.tretina', _C_NIKE_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0m', 'home_p2_totals'): TierRule(
            '{h}: počet gólov 2. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-0bo.json"),
        ('NikeSK', '10550', 'home_p2_totals'): TierRule('{h} počet gólov 2.tretina', _C_NIKE_RT),
        ('FortunaSK', 'ufo:mtyp:0w-0n', 'away_p2_totals'): TierRule(
            '{a}: počet gólov 2. tretine {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-0bo.json"),
        ('NikeSK', '10551', 'away_p2_totals'): TierRule('{a} počet gólov 2.tretina', _C_NIKE_RT),
        # --- p1/p2/p3 btts ---
        ('FortunaSK', 'ufo:mtyp:0w-0o', 'p1_btts'): TierRule(
            'Každý z tímov dá gól v 1. tretine', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('Tipos', '110', 'p1_btts'): TierRule('1. tretina - Obaja dajú gól', _C_TIPOS_RT),
        ('NikeSK', '3184', 'p1_btts'): TierRule(
            'Obaja dajú gól v 1.tretine', f"{_C_NIKE_RT}; docs/Nike/README.md:77"),
        ('FortunaSK', 'ufo:mtyp:0w-0o', 'p2_btts'): TierRule(
            'Každý z tímov dá gól v 2. tretine', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('Tipos', '110', 'p2_btts'): TierRule('2. tretina - Obaja dajú gól', _C_TIPOS_RT),
        ('NikeSK', '4131', 'p2_btts'): TierRule(
            'Obaja dajú gól v 2.tretine', f"{_C_NIKE_RT}; docs/Nike/README.md:77"),
        ('FortunaSK', 'ufo:mtyp:0w-0o', 'p3_btts'): TierRule(
            'Každý z tímov dá gól v 3. tretine', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('Tipos', '110', 'p3_btts'): TierRule('3. tretina - Obaja dajú gól', _C_TIPOS_RT),
        ('NikeSK', '4132', 'p3_btts'): TierRule(
            'Obaja dajú gól v 3.tretine', f"{_C_NIKE_RT}; docs/Nike/README.md:77"),
        # --- dc / p1..p3_dc (60 min / tretiny; krížové trhy) ---
        ('Tipos', '20', 'dc'): TierRule('Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '363', 'dc'): TierRule('Zápas – dvojtip', _C_NIKE_RT),
        ('MonacoBetSK', '585', 'dc'): TierRule('Double chance', _C_PERIX_RT),
        ('Tipos', '117', 'p1_dc'): TierRule('1. tretina - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '383', 'p1_dc'): TierRule('1.tretina – dvojtip', _C_NIKE_RT),
        ('Tipos', '117', 'p2_dc'): TierRule('2. tretina - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '384', 'p2_dc'): TierRule('2.tretina – dvojtip', _C_NIKE_RT),
        ('Tipos', '117', 'p3_dc'): TierRule('3. tretina - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '385', 'p3_dc'): TierRule('3.tretina – dvojtip', _C_NIKE_RT),
        # --- dnb (60 min; IBA Niké §14 bod 10 × PERIX) ---
        ('NikeSK', '636', 'dnb'): TierRule('Stávka bez remízy', _C_NIKE_DNB),
        ('MonacoBetSK', '592', 'dnb'): TierRule('Draw no bet', _C_PERIX_RT),
        # --- rt_margin (60 min; Fortuna × Tipos) ---
        ('FortunaSK', 'ufo:mtyp:0w-03', 'rt_margin'): TierRule(
            'Víťazný náskok v zápase',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:300-303; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('Tipos', '23', 'rt_margin'): TierRule(
            'Víťazný rozdiel', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_31.json.gz"),
        # --- x:h2h_regtime&rt_totals (60 min, .5 len) ---
        ('FortunaSK', 'ufo:mtyp:0w-0c', 'x:h2h_regtime&rt_totals'): TierRule(
            'Výsledok zápasu a počet gólov v zápase {x}',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:357-363; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('Tipos', '44', 'x:h2h_regtime&rt_totals'): TierRule(
            '1x2 a celkový počet gólov',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:397; surebet/bookmakers/tipos/fixtures/events_31.json.gz"),
        ('MonacoBetSK', '652', 'x:h2h_regtime&rt_totals'): TierRule(
            '1x2 & total',
            f"{_C_PERIX_RT}; surebet/bookmakers/monacobet/fixtures/indoor.json; surebet/bookmakers/monacobet/fixtures/labels.json"),
    },
    'soccer': {
        ('TipsportSK', 'WINNER_3W-1/2', '1h_h2h'): TierRule('Výsledok 1. polčasu', _C_NATIVE),
        ('TipsportSK', 'WINNER_3W-2/2', '2h_h2h'): TierRule('Výsledok 2. polčasu', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_HOME-1/1', 'ah'): TierRule('Handicap v zápase', _C_NATIVE),
        ('TipsportSK', 'ASIAN_HANDICAP_2W_AWAY-1/1', 'ah'): TierRule('Handicap v zápase', _C_NATIVE),
        ('Tipos', '28', 'away_totals'): TierRule('{a} celkový počet gólov', _C_NATIVE),
        ('TipsportSK', 'TOTAL_PARTICIPANT-1/1', 'away_totals'): TierRule('Počet gólov tímu v zápase', _C_NATIVE),
        ('Synottip', '36', 'btts'): TierRule('Obaja dajú gól', _C_NATIVE),
        ('TipsportSK', 'BOTH_SHOOTS_X_GOALS-1/1', 'btts'): TierRule('Každý tím dá v zápase', _C_NATIVE),
        ('TipsportSK', 'BOTH_SHOOT_GOALS_1', 'btts'): TierRule('BOTH_SHOOT_GOALS_1', _C_NATIVE),
        ('MonacoBetSK', '156', 'home_range'): TierRule('Home exact goals', _C_NATIVE),
        ('Tipos', '30', 'home_range'): TierRule('{h} presný počet gólov', _C_NATIVE),
        ('Tipos', '27', 'home_totals'): TierRule('{h} celkový počet gólov', _C_NATIVE),
        ('TipsportSK', 'TOTAL_PARTICIPANT-1/1', 'home_totals'): TierRule('Počet gólov tímu v zápase', _C_NATIVE),
        ('TipsportSK', 'WINNER_AND_BOTH_SHOOT_GOAL-1/1', 'x:h2h&btts'): TierRule('Výsledok zápasu a góly tímov', _C_NATIVE),
        ('MonacoBetSK', '649', 'x:totals&btts'): TierRule('Total & both teams to score', _C_NATIVE),
        # --- h2h (90 min 1X2) ---
        ('Tipos', '19', 'h2h'): TierRule('Zápas', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:00-00', 'h2h'): TierRule(
            'Výsledok zápasu', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Stake', '1', 'h2h'): TierRule('1x2', _C_STAKE_SOCCER),
        ('TipsportSK', 'WINNER_WHOLE_MATCH', 'h2h'): TierRule('WINNER_WHOLE_MATCH', _C_TIPS_RT),
        ('TipsportSK', 'WINNER_3W-1/1', 'h2h'): TierRule('Výsledok zápasu', _C_TIPS_RT),
        ('MonacoBetSK', '552', 'h2h'): TierRule('1x2', _C_PERIX_RT),
        ('NikeSK', '361', 'h2h'): TierRule('Zápas', _C_NIKE_RT),
        ('Synottip', '19', 'h2h'): TierRule('Zápas', _C_SYNOT_RT),
        # --- 1h_h2h / 2h_h2h ---
        ('FortunaSK', 'ufo:mtyp:00-2d', '1h_h2h'): TierRule(
            'Výsledok 1. polčasu', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '223', '1h_h2h'): TierRule('1. polčas', _C_NIKE_RT),
        ('Tipos', '64', '1h_h2h'): TierRule('1. polčas', _C_TIPOS_RT),
        ('Synottip', '64', '1h_h2h'): TierRule('1. polčas', _C_SYNOT_RT),
        ('MonacoBetSK', '681', '1h_h2h'): TierRule('1st half - 1x2', _C_PERIX_RT),
        ('FortunaSK', 'ufo:mtyp:00-2w', '2h_h2h'): TierRule(
            '2.polčas', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '374', '2h_h2h'): TierRule('2. polčas', _C_NIKE_RT),
        ('Tipos', '81', '2h_h2h'): TierRule('2. polčas', _C_TIPOS_RT),
        ('Synottip', '81', '2h_h2h'): TierRule('2. polčas', _C_SYNOT_RT),
        ('MonacoBetSK', '287', '2h_h2h'): TierRule('2nd half - 1x2', _C_PERIX_RT),
        # --- totals / home_totals / away_totals (.5 len; bez TIPOS 27/28) ---
        ('FortunaSK', 'ufo:mtyp:00-0u', 'totals'): TierRule(
            'Počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '25', 'totals'): TierRule('Celkový počet gólov', _C_TIPOS_RT),
        ('Synottip', '25', 'totals'): TierRule('Celkový počet gólov', _C_SYNOT_RT),
        ('NikeSK', '3675', 'totals'): TierRule('{h} - {a} Počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '610', 'totals'): TierRule('Total', _C_PERIX_RT),
        ('TipsportSK', 'ASIAN_TOTAL-1/1', 'totals'): TierRule('Počet gólov v zápase', _C_TIPS_RT_TOTALS),
        ('FortunaSK', 'ufo:mtyp:00-10', 'home_totals'): TierRule(
            '{h} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '27', 'home_totals'): TierRule('Tím1 celkový počet gólov', _C_SYNOT_RT),
        ('NikeSK', '623', 'home_totals'): TierRule('{h} - {a}: {h} počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '616', 'home_totals'): TierRule('Home total', _C_PERIX_RT),
        ('FortunaSK', 'ufo:mtyp:00-13', 'away_totals'): TierRule(
            '{a} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '28', 'away_totals'): TierRule('Tím2 celkový počet gólov', _C_SYNOT_RT),
        ('NikeSK', '624', 'away_totals'): TierRule('{h} - {a}: {a} počet gólov hosti', _C_NIKE_RT),
        ('MonacoBetSK', '621', 'away_totals'): TierRule('Away total', _C_PERIX_RT),
        # --- 1h_totals / 2h_totals (.5 len) ---
        ('FortunaSK', 'ufo:mtyp:00-2i', '1h_totals'): TierRule(
            'Počet gólov v 1. polčase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '69', '1h_totals'): TierRule('1. polčas - Počet gólov', _C_TIPOS_RT),
        ('Synottip', '69', '1h_totals'): TierRule('1. polčas - Počet gólov', _C_SYNOT_RT),
        ('NikeSK', '507', '1h_totals'): TierRule('{h} - {a}: 1. polčas počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '260', '1h_totals'): TierRule('1st half - total', _C_PERIX_RT),
        ('FortunaSK', 'ufo:mtyp:00-3b', '2h_totals'): TierRule(
            'Počet gólov v 2. polčase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '89', '2h_totals'): TierRule('2. polčas - Počet gólov', _C_TIPOS_RT),
        ('Synottip', '89', '2h_totals'): TierRule('2. polčas - Počet gólov', _C_SYNOT_RT),
        ('NikeSK', '508', '2h_totals'): TierRule('{h} - {a}: 2. polčas počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '301', '2h_totals'): TierRule('2nd half - total', _C_PERIX_RT),
        # --- home/away 1h/2h totals (.5 len; bez TIPOS 70/71/90/91 pre 14/7a) ---
        ('FortunaSK', 'ufo:mtyp:00-2j', 'home_1h_totals'): TierRule(
            '1.poločas: {h} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '4393', 'home_1h_totals'): TierRule('1.polčas počet gólov {h}', _C_NIKE_RT),
        ('MonacoBetSK', '265', 'home_1h_totals'): TierRule('1st half - Home total', _C_PERIX_RT),
        ('Synottip', '70', 'home_1h_totals'): TierRule('1. polčas - Tím1 počet gólov', _C_SYNOT_RT),
        ('FortunaSK', 'ufo:mtyp:00-2k', 'away_1h_totals'): TierRule(
            '1.polčas: {a} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '4396', 'away_1h_totals'): TierRule('1.polčas počet gólov {a}', _C_NIKE_RT),
        ('MonacoBetSK', '270', 'away_1h_totals'): TierRule('1st half - Away total', _C_PERIX_RT),
        ('Synottip', '71', 'away_1h_totals'): TierRule('1. polčas - Tím2 počet gólov', _C_SYNOT_RT),
        ('FortunaSK', 'ufo:mtyp:00-3c', 'home_2h_totals'): TierRule(
            '2.polčas: {h} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '4395', 'home_2h_totals'): TierRule('2.polčas počet gólov {h}', _C_NIKE_RT),
        ('MonacoBetSK', '304', 'home_2h_totals'): TierRule('2nd half - Home total', _C_PERIX_RT),
        ('Synottip', '90', 'home_2h_totals'): TierRule('2. polčas - Tím1 počet gólov', _C_SYNOT_RT),
        ('FortunaSK', 'ufo:mtyp:00-3d', 'away_2h_totals'): TierRule(
            '2.polčas: {a} počet gólov {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '4397', 'away_2h_totals'): TierRule('2.polčas počet gólov {a}', _C_NIKE_RT),
        ('MonacoBetSK', '305', 'away_2h_totals'): TierRule('2nd half - Away total', _C_PERIX_RT),
        ('Tipos', '91', 'away_2h_totals'): TierRule('2. polčas - Tím2 počet gólov', _C_NATIVE),
        ('Synottip', '91', 'away_2h_totals'): TierRule('2. polčas - Tím2 počet gólov', _C_SYNOT_RT),
        # --- btts / 1h_btts / 2h_btts ---
        ('Tipos', '36', 'btts'): TierRule('Obaja dajú gól', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:00-1c', 'btts'): TierRule(
            'Každý z tímov dá gól', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '122', 'btts'): TierRule('{h} - {a} Obaja dajú gól', _C_NIKE_RT),
        ('MonacoBetSK', '636', 'btts'): TierRule('Both teams to score', _C_PERIX_RT),
        ('Tipos', '74', '1h_btts'): TierRule('1. polčas - Obaja dajú gól', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:00-2n', '1h_btts'): TierRule(
            '1.polčas: oba tímy dajú gól', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '168', '1h_btts'): TierRule('{h} - {a}: Obaja dajú gól 1.pol.', _C_NIKE_RT),
        ('MonacoBetSK', '279', '1h_btts'): TierRule('1st half - both teams to score', _C_PERIX_RT),
        ('Tipos', '94', '2h_btts'): TierRule('2. polčas - Obaja dajú gól', _C_TIPOS_RT),
        ('FortunaSK', 'ufo:mtyp:00-3g', '2h_btts'): TierRule(
            'Both teams to score in 2nd half', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '169', '2h_btts'): TierRule('{h} - {a}: Obaja dajú gól 2.pol.', _C_NIKE_RT),
        ('MonacoBetSK', '309', '2h_btts'): TierRule('2nd half - both teams to score', _C_PERIX_RT),
        # --- ah / 1h_ah / 2h_ah ---
        ('Tipos', '24', 'ah'): TierRule('Handicap', TIPOS_GOAL_AH),
        ('FortunaSK', 'ufo:mtyp:00-0b', 'ah'): TierRule(
            'Handicap {x:+}', f"{_C_FORT_HC}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('NikeSK', '458', 'ah'): TierRule('Handicap', _C_NIKE_HC),
        ('Synottip', '24', 'ah'): TierRule('Handicap', _C_SYNOT_HC),
        ('MonacoBetSK', '604', 'ah'): TierRule('Handicap', _C_PERIX_HC),
        ('FortunaSK', 'ufo:mtyp:00-2h', '1h_ah'): TierRule(
            '1.polčas: handicap', f"{_C_FORT_HC}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '68', '1h_ah'): TierRule('1. polčas - Handicap', _C_SYNOT_HC),
        ('FortunaSK', 'ufo:mtyp:00-37', '2h_ah'): TierRule(
            '2.polčas: handicap', f"{_C_FORT_HC}; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '85', '2h_ah'): TierRule('2. polčas - Handicap', _C_SYNOT_HC),
        # --- eh / 1h_eh / 2h_eh (3-way európsky handicap, nenulové celé čiary, riadny čas) ---
        ('FortunaSK', 'ufo:mtyp:00-61', 'eh'): TierRule(
            'Zápas: handicap {ab}',
            f"{_C_FORT_HC}; surebet/bookmakers/fortuna/mapping.py:220-223; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '22', 'eh'): TierRule(
            'Handicap {ab}',
            f"{_C_SYNOT_HC}; surebet/bookmakers/synottip/mapping.py:60-64,129; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('Tipos', '22', 'eh'): TierRule('Handicap {ab}', _C_TIPOS_EH),
        ('FortunaSK', 'ufo:mtyp:00-5z', '1h_eh'): TierRule(
            '1.polčas: handicap {ab}',
            f"{_C_FORT_HC}; surebet/bookmakers/fortuna/mapping.py:243-245; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '169', '1h_eh'): TierRule(
            '1. polčas - Handicap {ab}',
            f"{_C_SYNOT_HC}; surebet/bookmakers/synottip/mapping.py:60-64,130-131; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('Tipos', '169', '1h_eh'): TierRule('1. polčas - Handicap {ab}', _C_TIPOS_EH),
        ('FortunaSK', 'ufo:mtyp:00-60', '2h_eh'): TierRule(
            '2.polčas: handicap ({ab})',
            f"{_C_FORT_HC}; surebet/bookmakers/fortuna/mapping.py:246-248; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Synottip', '487', '2h_eh'): TierRule(
            '2. polčas - Handicap {ab}',
            f"{_C_SYNOT_HC}; surebet/bookmakers/synottip/mapping.py:60-64,132-133; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('Tipos', '487', '2h_eh'): TierRule('2. polčas - Handicap {ab}', _C_TIPOS_EH),
        # --- dc / 1h_dc / 2h_dc (krížové trhy; bez Fortuny/Synottipu/Tipsportu/Staku) ---
        ('Tipos', '20', 'dc'): TierRule('Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '361', 'dc'): TierRule('Zápas – dvojtip', _C_NIKE_RT),
        ('MonacoBetSK', '581', 'dc'): TierRule('Double chance', _C_PERIX_RT),
        ('Tipos', '66', '1h_dc'): TierRule('1. polčas - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '223', '1h_dc'): TierRule('1. polčas – dvojtip', _C_NIKE_RT),
        ('MonacoBetSK', '692', '1h_dc'): TierRule('1st half - double chance', _C_PERIX_RT),
        ('Tipos', '82', '2h_dc'): TierRule('2. polčas - Dvojtip', _C_TIPOS_RT),
        ('NikeSK', '374', '2h_dc'): TierRule('2. polčas – dvojtip', _C_NIKE_RT),
        ('MonacoBetSK', '292', '2h_dc'): TierRule('2nd half - double chance', _C_PERIX_RT),
        # --- dnb / 1h_dnb / 2h_dnb (krížové trhy; IBA Niké §14 bod 10 × PERIX) ---
        ('NikeSK', '627', 'dnb'): TierRule('Stávka bez remízy', _C_NIKE_DNB),
        ('MonacoBetSK', '587', 'dnb'): TierRule('Draw no bet', _C_PERIX_RT),
        ('NikeSK', '657', '1h_dnb'): TierRule('1. polčas stávka bez remízy', _C_NIKE_DNB),
        ('MonacoBetSK', '695', '1h_dnb'): TierRule('1st half - draw no bet', _C_PERIX_RT),
        ('NikeSK', '658', '2h_dnb'): TierRule('2. polčas stávka bez remízy', _C_NIKE_DNB),
        ('MonacoBetSK', '294', '2h_dnb'): TierRule('2nd half - draw no bet', _C_PERIX_RT),
        # --- margin / range / 1h_range / 2h_range (osové trhy; Fortuna × Tipos; bez Tipos 30/31/55) ---
        ('FortunaSK', 'ufo:mtyp:00-09', 'margin'): TierRule(
            'Víťazný náskok',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:333-336; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '23', 'margin'): TierRule(
            'Víťazný rozdiel', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-24', 'range'): TierRule(
            'Multigóly',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:311-313; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '29', 'range'): TierRule(
            'Presný počet gólov', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Tipos', '32', 'range'): TierRule(
            'Rozpätie gólov', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('NikeSK', '3727', 'range'): TierRule('{h} - {a} Rozpätie gólov', _C_NIKE_RANGE),
        ('NikeSK', '3728', 'range'): TierRule('{h} - {a} Presný počet gólov v zápase', _C_NIKE_RANGE),
        ('FortunaSK', 'ufo:mtyp:00-29', '1h_range'): TierRule(
            '1.poločas: multigóly',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:314-315; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '72', '1h_range'): TierRule(
            '1. polčas - Presný počet gólov', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-2a', '2h_range'): TierRule(
            '2.poločas: multigóly',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:316-317; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-3e', '2h_range'): TierRule(
            '2.polčas: presne gólov',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:330-332; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '92', '2h_range'): TierRule(
            '2. polčas - Presný počet gólov', f"{_C_TIPOS_INT}; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        # --- samostatné kombinované trhy v riadnom čase (`x:...`, .5 totals len; 0 BTTS combo pre SYNOTtip) ---
        ('FortunaSK', 'ufo:mtyp:00-1l', 'x:h2h&totals'): TierRule(
            'Výsledok zápasu a počet gólov v zápase {x}',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:351-356; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '44', 'x:h2h&totals'): TierRule(
            '1x2 a celkový počet gólov',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:120-121,396; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Synottip', '44', 'x:h2h&totals'): TierRule(
            '1x2 a celkový počet gólov',
            f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/mapping.py:65-69,134-135; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('NikeSK', '3128', 'x:h2h&totals'): TierRule(
            '{h}-{a}: Výsledok a počet gólov v zápase',
            f"{_C_NIKE_RT}; surebet/bookmakers/nike/fixtures/prematch.json.gz"),
        ('MonacoBetSK', '650', 'x:h2h&totals'): TierRule(
            '1x2 & total',
            f"{_C_PERIX_RT}; surebet/bookmakers/monacobet/fixtures/detail.json; surebet/bookmakers/monacobet/fixtures/labels.json"),
        ('FortunaSK', 'ufo:mtyp:00-2v', 'x:1h_h2h&h2h&1h_totals'): TierRule(
            'Polčas/zápas a 1.polčas počet gólov {x}',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:398-407; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '485', 'x:1h_h2h&h2h&1h_totals'): TierRule(
            '1. polčas / zápas a počet gólov v 1. polčase',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:123,407-408; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Synottip', '485', 'x:1h_h2h&h2h&1h_totals'): TierRule(
            '1. polčas / zápas a počet gólov v 1. polčase',
            f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/mapping.py:65-69,138-139; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('MonacoBetSK', '874', 'x:1h_h2h&h2h&1h_totals'): TierRule(
            'Halftime/fulltime & 1st half total',
            f"{_C_PERIX_RT}; surebet/bookmakers/monacobet/fixtures/detail.json; surebet/bookmakers/monacobet/fixtures/labels.json"),
        ('Tipos', '484', 'x:1h_h2h&h2h&totals'): TierRule(
            '1. polčas / zápas a počet gólov',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:123,406; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Synottip', '484', 'x:1h_h2h&h2h&totals'): TierRule(
            '1. polčas / zápas a celkový počet gólov',
            f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/mapping.py:65-69,136-137; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('MonacoBetSK', '873', 'x:1h_h2h&h2h&totals'): TierRule(
            'Halftime/fulltime & total',
            f"{_C_PERIX_RT}; surebet/bookmakers/monacobet/fixtures/detail.json; surebet/bookmakers/monacobet/fixtures/labels.json"),
        ('FortunaSK', 'ufo:mtyp:00-1n', 'x:1h_h2h&h2h'): TierRule(
            'Výsledok 1. polčasu a výsledok zápasu',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:393-397; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '46', 'x:1h_h2h&h2h'): TierRule(
            '1. polčas / zápas',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:89-91,438; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Synottip', '46', 'x:1h_h2h&h2h'): TierRule(
            '1. polčas / zápas',
            f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('NikeSK', '115', 'x:1h_h2h&h2h'): TierRule(
            '{h} - {a} 1.polčas a zápas',
            f"{_C_NIKE_RT}; surebet/bookmakers/nike/fixtures/prematch.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-20', 'x:2h_h2h&2h_totals'): TierRule(
            '2.polčas: výsledok/počet gólov {x}',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:364-369; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '248', 'x:2h_h2h&2h_totals'): TierRule(
            '2. polčas - Výsledok a počet gólov',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:123,401; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('Synottip', '248', 'x:2h_h2h&2h_totals'): TierRule(
            '2. polčas - Výsledok a počet gólov',
            f"{_C_SYNOT_RT}; surebet/bookmakers/synottip/fixtures/prematch_ext_3925289.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-1j', 'x:h2h&btts'): TierRule(
            'Zápas/oba tímy dajú gól',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:370-374; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '42', 'x:h2h&btts'): TierRule(
            'Výsledok a obaja dajú gól',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:122,402; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('NikeSK', '810', 'x:h2h&btts'): TierRule(
            '{h}-{a} Výsledok a obaja dajú gól',
            f"{_C_NIKE_RT}; surebet/bookmakers/nike/fixtures/prematch.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-2q', 'x:1h_h2h&1h_btts'): TierRule(
            '1.polčas: výsledok/oba tímy dajú gól',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:375-380; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '77', 'x:1h_h2h&1h_btts'): TierRule(
            '1. polčas - Výsledok a obaja dajú gól',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:122,403; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-1k', 'x:totals&btts'): TierRule(
            'Oba tímy dajú gól/počet gólov {x}',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:381-386; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '43', 'x:totals&btts'): TierRule(
            'Počet gólov v zápase a obaja dajú gól',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:122,405; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
        ('NikeSK', '3731', 'x:totals&btts'): TierRule(
            '{h} - {a} Obaja dajú gól a počet gólov v zápase',
            f"{_C_NIKE_RT}; surebet/bookmakers/nike/fixtures/prematch.json.gz"),
        ('FortunaSK', 'ufo:mtyp:00-26', 'x:1h_btts&2h_btts'): TierRule(
            '1.polčas/2.polčas Oba tímy dajú gól',
            f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:387-392; surebet/fortuna/fixtures/detail_1xn-014.json.gz"),
        ('Tipos', '57', 'x:1h_btts&2h_btts'): TierRule(
            'Oba tímy skórujú v 1. polčase / 2. polčase',
            f"{_C_TIPOS_RT}; surebet/bookmakers/tipos/mapping.py:124-126,441; surebet/bookmakers/tipos/fixtures/events_28.json.gz"),
    },
    'tabletennis': {
        # --- h2h (riadne dohraný zápas; odklad/skreč ostávajú unverified) ---
        ('NikeSK', '2782', 'h2h'): TierRule('Víťaz zápasu', _C_NIKE_SET),
        ('FortunaSK', 'ufo:mtyp:0j-00', 'h2h'): TierRule(
            'Víťaz zápasu', f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:528,556"),
        ('Tipos', '2', 'h2h'): TierRule('Víťaz zápasu', _C_TIPOS_SET),
        ('Synottip', '2', 'h2h'): TierRule('Víťaz zápasu', _C_SYNOT_2W),
        ('MonacoBetSK', '1211', 'h2h'): TierRule('Winner', _C_PERIX_TT),
        # --- pts_totals (riadne dohraný zápas, .5 len) ---
        ('Tipos', '197', 'pts_totals'): TierRule('Celkový počet bodov', _C_TIPOS_SET),
        ('MonacoBetSK', '382', 'pts_totals'): TierRule('Total points', _C_PERIX_TT),
    },
    'tennis': {
        # --- h2h / set1_h2h / set2_h2h ---
        ('FortunaSK', 'ufo:mtyp:0x-01', 'h2h'): TierRule(
            'Víťaz zápasu', f"{_C_FORT_RT}; surebet/bookmakers/fortuna/mapping.py:482,555"),
        ('NikeSK', '367', 'h2h'): TierRule('Víťaz zápasu', _C_NIKE_SET),
        ('Tipos', '2', 'h2h'): TierRule('Víťaz zápasu', _C_TIPOS_SET),
        ('Synottip', '2', 'h2h'): TierRule('Víťaz zápasu', _C_SYNOT_2W),
        ('NikeSK', '235', 'set1_h2h'): TierRule('1.set', _C_NIKE_SET),
        ('Tipos', '6', 'set1_h2h'): TierRule('1. set - Víťaz', _C_TIPOS_SET),
        ('NikeSK', '236', 'set2_h2h'): TierRule('2.set', _C_NIKE_SET),
        ('Tipos', '6', 'set2_h2h'): TierRule('2. set - Víťaz', _C_TIPOS_SET),
    },
    'volleyball': {
        ('FortunaSK', 'ufo:mtyp:0m-00', 'h2h'): TierRule('Víťaz zápasu', _C_NATIVE),
        ('MonacoBetSK', '1213', 'h2h'): TierRule('Winner', _C_NATIVE),
        ('NikeSK', '366', 'h2h'): TierRule('Víťaz zápasu', _C_NATIVE),
        ('Synottip', '2', 'h2h'): TierRule('Víťaz zápasu', _C_NATIVE),
        ('Tipos', '2', 'h2h'): TierRule('Víťaz zápasu', _C_NATIVE),
        ('TipsportSK', 'WINNER_2W-1/1', 'h2h'): TierRule('Víťaz zápasu', _C_NATIVE),
        ('TipsportSK', 'WINNER_WHOLE_MATCH', 'h2h'): TierRule('WINNER_WHOLE_MATCH', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-01', 'sets_ah'): TierRule('Handicap setov v zápase {x}', _C_NATIVE),
        ('Tipos', '9', 'sets_ah'): TierRule('Sety - Handicap', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-0b', 'pts_totals'): TierRule('Počet bodov v zápase {x}', _C_NATIVE),
        ('MonacoBetSK', '383', 'pts_totals'): TierRule('Total points', _C_NATIVE),
        ('Tipos', '197', 'pts_totals'): TierRule('Celkový počet bodov', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-09', 'set1_h2h'): TierRule('Víťaz 1. setu', _C_NATIVE),
        ('TipsportSK', 'WINNER_2W-1/s', 'set1_h2h'): TierRule('Víťaz 1. setu', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-0c', 'set1_pts_ah'): TierRule('Handicap bodov v 1. sete', _C_NATIVE),
        ('NikeSK', '3140', 'set1_pts_ah'): TierRule('Prvý set - handicap body', _C_NATIVE),
        ('Tipos', '265', 'set1_pts_ah'): TierRule('1. set - Body handicap', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-0d', 'set1_pts_totals'): TierRule('Počet bodov v 1. sete {x}', _C_NATIVE),
        ('FortunaSK', 'ufo:mtyp:0m-0f', 'sets_totals'): TierRule('Počet setov v zápase {x}', _C_NATIVE),
        ('Tipos', '350', 'sets_totals'): TierRule('Počet setov', _C_NATIVE),
        # --- set1/set2/set3 víťaz + set1 body (.5): zlatý set ich nikdy nemôže ovplyvniť (set4/set5 vylúčené) ---
        ('NikeSK', '217', 'set1_h2h'): TierRule('1.set', _C_NIKE_SET),
        ('Tipos', '6', 'set1_h2h'): TierRule('1. set - Víťaz', _C_TIPOS_SET),
        ('MonacoBetSK', '521', 'set1_h2h'): TierRule('{!setnr} set - winner', _C_PERIX_VB_SET),
        ('NikeSK', '218', 'set2_h2h'): TierRule('2.set', _C_NIKE_SET),
        ('Tipos', '6', 'set2_h2h'): TierRule('2. set - Víťaz', _C_TIPOS_SET),
        ('MonacoBetSK', '521', 'set2_h2h'): TierRule('{!setnr} set - winner', _C_PERIX_VB_SET),
        ('NikeSK', '219', 'set3_h2h'): TierRule('3.set', _C_NIKE_SET),
        ('Tipos', '6', 'set3_h2h'): TierRule('3. set - Víťaz', _C_TIPOS_SET),
        ('MonacoBetSK', '521', 'set3_h2h'): TierRule('{!setnr} set - winner', _C_PERIX_VB_SET),
        ('NikeSK', '230', 'set1_pts_totals'): TierRule('{h} - {a}: počet bodov 1.set', _C_NIKE_SET),
        ('Tipos', '266', 'set1_pts_totals'): TierRule('1. set - Počet bodov', _C_TIPOS_SET),
    },
}

# PERIX (MonacoBetSK): (šport, bc) -> {rola: (tt_id, presný natívny text z fixtures/labels.json)}.
# Každý riadok overený proti `surebet/bookmakers/monacobet/fixtures/labels.json` a `mapping.py`.
_PERIX: dict[tuple[str, str], dict[str, tuple[str, str]]] = {
    ('basketball', '140'): {
        'home': ('50291', 'Domáci'),
        'away': ('50293', 'Hostia'),
    },
    ('volleyball', '1213'): {
        'home': ('1', '$h vyhráva'),
        'away': ('3', '$a vyhráva'),
    },
    ('volleyball', '383'): {
        'over': ('50887', 'over/under poena plus'),
        'under': ('50885', 'over/under poena minus'),
    },
    ('basketball', '871'): {
        'over': ('202963', '{!quarternr} quarter - Home total_+ {total}'),
        'under': ('202964', '{!quarternr} quarter - Home total_- {total}'),
    },
    ('basketball', '872'): {
        'over': ('202965', '{!quarternr} quarter - Away total_+ {total}'),
        'under': ('202966', '{!quarternr} quarter - Away total_- {total}'),
    },
    ('basketball', '378'): {
        'over': ('201175', '{!quarternr} quarter - total_+ {total}'),
        'under': ('201176', '{!quarternr} quarter - total_- {total}'),
    },
    ('soccer', '649'): {
        'over+yes': ('50904', 'Oba tímy strelia aspoň jeden gól a bude ich viac ako je ponúknutý limit'),
        'under+yes': ('50903', 'Oba tímy strelia aspoň jeden gól a bude ich menej ako je ponúknutý limit'),
        'over+no': ('51623', 'Aspoň jeden tím nestrelí gól a padne viac gólov, ako je ponúknutý limit'),
        'under+no': ('51622', 'Aspoň jeden tím nestrelí gól a padne menej gólov, ako je ponúknutý limit'),
    },
    ('soccer', '156'): {
        '0:0': ('239', '$h nedá gól v zápase'),
        '1:1': ('323', '$h dá presne 1 gól v zápase'),
        '2:2': ('324', '$h dá presne 2 góly v zápase'),
        '3:': ('276', '$h dá 3 alebo viac gólov v zápase'),
    },
    # --- soccer ---
    ('soccer', '552'): {
        'home': ('1', '$h vyhrá'),
        'draw': ('2', 'Remíza'),
        'away': ('3', '$a vyhrá'),
    },
    ('soccer', '681'): {
        'home': ('4', '$h vyhrá v 1. polčase'),
        'draw': ('5', 'Remíza v 1. polčase'),
        'away': ('6', '$a vyhrá v 1. polčase'),
    },
    ('soccer', '287'): {
        'home': ('235', '$h vyhrá v 2. polčase'),
        'draw': ('236', 'Remíza v 2. polčase'),
        'away': ('237', '$a vyhrá v 2. polčase'),
    },
    ('soccer', '636'): {
        'yes': ('272', 'Oba tímy daju aspoň 1 gól'),
        'no': ('273', 'Jeden tím nedá gól'),
    },
    ('soccer', '279'): {
        'yes': ('291', 'Oba tímy dajú gól v 1. polčase'),
        'no': ('292', 'Aspoň jeden tím nedá gól v 1. polčase'),
    },
    ('soccer', '309'): {
        'yes': ('299', 'Oba tímy daju aspoň 1 gól v 2. polčase'),
        'no': ('300', 'Jeden z tímov nedá gól v 2. polčase'),
    },
    ('soccer', '610'): {
        'over': ('227', 'Bude viac gólov ako ponuknutý limit'),
        'under': ('228', 'Bude menej gólov ako ponuknutý limit'),
    },
    ('soccer', '616'): {
        'over': ('356', 'Domáci tím dá viac gólov ako ponuknutý limit'),
        'under': ('355', 'Domáci tím dá menej gólov ako ponuknutý limit'),
    },
    ('soccer', '621'): {
        'over': ('358', 'Hosť dá viac gólov ako ponuknutý limit'),
        'under': ('357', 'Hosť dá menej gólov ako ponuknutý limit'),
    },
    ('soccer', '260'): {
        'over': ('229', 'Viac gólov v 1. polčase ako ponúknuty limit'),
        'under': ('230', 'Menej gólov v 1. polčase ako ponúknuty limit'),
    },
    ('soccer', '265'): {
        'over': ('372', '$h dá viac gólov ako ponuknutý limit v 1. polčase'),
        'under': ('371', '$h dá menej gólov ako ponuknutý limit v 1. polčase'),
    },
    ('soccer', '270'): {
        'over': ('374', '$a dá viac gólov ako ponuknutý limit v 1. polčase'),
        'under': ('373', '$a dá menej gólov ako ponuknutý limit v 1. polčase'),
    },
    ('soccer', '301'): {
        'over': ('392', 'Viac gólov v 2. polčase ako ponuknutý limit'),
        'under': ('390', 'Menej gólov v 2. polčase ako ponuknutý limit'),
    },
    ('soccer', '304'): {
        'over': ('394', '$h strelí v 2. polčase viac gólov, ako je ponúknutý limit'),
        'under': ('393', '$h strelí v 2. polčase menej gólov, ako je ponúknutý limit'),
    },
    ('soccer', '305'): {
        'over': ('396', '$a strelí v 2. polčase viac gólov, ako je ponúknutý limit'),
        'under': ('395', '$a strelí v 2. polčase menej gólov, ako je ponúknutý limit'),
    },
    ('soccer', '604'): {
        'home': ('53877', '$h vyhráva na základe handicapu'),
        'away': ('53878', '$a vyhráva na základe handicapu'),
    },
    ('soccer', '581'): {
        '1X': ('7', '$h vyhrá alebo remíza na konci zápasu'),
        '12': ('8', '$h vyhrá alebo $a vyhrá'),
        'X2': ('9', '$a vyhrá alebo bude remíza na konci zápasu'),
    },
    ('soccer', '692'): {
        '1X': ('397', '$h vyhrá alebo remíza v 1. polčase'),
        '12': ('398', '$h alebo $a vyhrá v 1. polčase'),
        'X2': ('399', '$a vyhrá alebo remíza v 1. polčase'),
    },
    ('soccer', '292'): {
        '1X': ('608', '$h vyhrá alebo bude remíza v 2. polčase'),
        '12': ('609', '$h alebo $a vyhrá v 2. polčase'),
        'X2': ('610', '$a vyhrá alebo bude remíza v 2. polčase'),
    },
    ('soccer', '587'): {
        'home': ('264', '$h vyhráva v zápase, v prípade remíze je kurz 1.00'),
        'away': ('265', '$a vyhráva v zápase, v prípade remíze je kurz 1.00'),
    },
    ('soccer', '695'): {
        'home': ('611', '$h vyhrá v 1. polčase, v prípade remízi kurz je 1.00'),
        'away': ('612', '$a vyhrá v 1. polčase, v prípade remízi kurz je 1.00'),
    },
    ('soccer', '294'): {
        'home': ('613', '$h vyhrá v 2. polčase, v prípade remízi kurz je 1.00'),
        'away': ('614', '$a vyhrá v 2. polčase, v prípade remízi kurz je 1.00'),
    },
    ('soccer', '650'): {
        'home+under': ('359', '$h vyhrá zápas a padne menej gólov, ako je ponúknutý limit'),
        'home+over': ('360', '$h vyhrá zápas a padne viac gólov, ako je ponúknutý limit'),
        'draw+under': ('50611', 'V zápase bude remíza a padne menej gólov, ako je ponúknutý limit'),
        'draw+over': ('50612', 'V zápase bude remíza a padne viac gólov, ako je ponúknutý limit'),
        'away+under': ('361', '$a vyhrá zápas a padne menej gólov, ako je ponúknutý limit'),
        'away+over': ('362', '$a vyhrá zápas a padne viac gólov, ako je ponúknutý limit'),
    },
    ('soccer', '873'): {
        'home+home+under': ('51226', '$h vyhrá 1. polčas/konečný výsledok a padne menej gólov, ako je ponúknutý limit'),
        'home+home+over': ('51227', '$h vyhrá 1. polčas/konečný výsledok a padne viac gólov, ako je ponúknutý limit'),
        'home+draw+under': ('51228', '$h vyhrá 1. polčas a na konci zápasu bude remíza a padne menej gólov, ako je ponúknutý limit'),
        'home+draw+over': ('51229', '$h vyhrá 1. polčas a na konci zápasu bude remíza a padne viac gólov, ako je ponúknutý limit'),
        'home+away+under': ('51230', '$h vyhrá 1. polčas zápasu a $a vyhrá na konci zápasu a padne menej gólov, ako je ponúknutý limit'),
        'home+away+over': ('51231', '$h vyhrá 1. polčas zápasu a $a vyhrá na konci zápasu a padne viac gólov, ako je ponúknutý limit'),
        'draw+home+under': ('51232', 'V 1. polčase bude remíza a na konci zápasu vyhrá $h a padne menej gólov, ako je ponúknutý limit'),
        'draw+home+over': ('51233', 'V 1. polčase bude remíza a na konci zápasu vyhrá $h a padne viac gólov, ako je ponúknutý limit'),
        'draw+draw+under': ('51234', 'V 1. polčase bude remíza a na konci zápasu bude tiež remíza a padne menej gólov, ako je ponúkaný limit'),
        'draw+draw+over': ('51235', 'V 1. polčase bude remíza a na konci zápasu bude tiež remíza a padne viac gólov, ako je ponúkaný limit'),
        'draw+away+under': ('51236', 'V 1. polčase bude remíza a na konci zápasu vyhrá $a a padne menej gólov, ako je ponúknutý limit'),
        'draw+away+over': ('51237', 'V 1. polčase bude remíza a na konci zápasu vyhrá $a a padne viac gólov, ako je ponúknutý limit'),
        'away+home+under': ('51238', '$a vyhrá 1. polčas zápasu a $h vyhrá na konci zápasu a padne menej gólov, ako je ponúknutý limit'),
        'away+home+over': ('51239', '$a vyhrá 1. polčas zápasu a $h vyhrá na konci zápasu a padne viac gólov, ako je ponúknutý limit'),
        'away+draw+under': ('51240', '$a vyhrá 1. polčas zápasu a na konci zápasu bude remíza a padne menej gólov, ako je ponúknutý limit'),
        'away+draw+over': ('51241', '$a vyhrá 1. polčas zápasu a na konci zápasu bude remíza a padne viac gólov, ako je ponúknutý limit'),
        'away+away+under': ('51242', '$a vyhrá 1. polčas/konečný výsledok a padne menej gólov, ako je ponúknutý limit'),
        'away+away+over': ('51243', '$a vyhrá 1. polčas/konečný výsledok a padne viac gólov, ako je ponúknutý limit'),
    },
    ('soccer', '874'): {
        'home+home+under': ('51298', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'home+home+over': ('51299', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'home+draw+under': ('51300', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'home+draw+over': ('51301', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'home+away+under': ('51302', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'home+away+over': ('51303', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'draw+home+under': ('51304', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'draw+home+over': ('51305', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'draw+draw+under': ('51306', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'draw+draw+over': ('51307', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'draw+away+under': ('51308', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'draw+away+over': ('51309', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'away+home+under': ('51310', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'away+home+over': ('51311', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'away+draw+under': ('51312', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'away+draw+over': ('51313', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
        'away+away+under': ('51314', 'Polčas/konečný výsledok a 1. polčas celkovo menej'),
        'away+away+over': ('51315', 'Polčas/konečný výsledok a 1. polčas celkovo viac'),
    },
    # --- icehockey ---
    ('icehockey', '562'): {
        'home': ('1', 'Domáci $h vyhrá 1'),
        'draw': ('2', 'Remíza'),
        'away': ('3', 'Hostia $a vyhrá 2'),
    },
    ('icehockey', '614'): {
        'over': ('227', 'Celkový počet gólov bude väčši ako ponúknuty limit'),
        'under': ('228', 'Celkový počet gólov bude menší ako ponúknuty limit'),
    },
    ('icehockey', '619'): {
        'over': ('356', '$h dá viac gólov ako ponuknutý limit'),
        'under': ('355', '$h dá menej gólov ako ponuknutý limit'),
    },
    ('icehockey', '624'): {
        'over': ('358', '$a dá viac gólov ako ponuknutý limit'),
        'under': ('357', '$a dá menej gólov ako ponuknutý limit'),
    },
    ('icehockey', '585'): {
        '1X': ('7', 'Nepreha domácich $h vyhrá alebo bude remíza na konci zápasu'),
        '12': ('8', '$h vyhráva alebo $a vyhráva na konci zápasu'),
        'X2': ('9', 'Hostia neprehrajú $a vyhrá alebo bude remíza na konci zápasu'),
    },
    ('icehockey', '592'): {
        'home': ('264', '$h vyhráva v zápase, v prípade remíze je kurz 1.00'),
        'away': ('265', '$a vyhráva v zápase, v prípade remíze je kurz 1.00'),
    },
    ('icehockey', '652'): {
        'home+under': ('359', '$h vyhrá a počet gólov je menší ako ponuknutý limit'),
        'home+over': ('360', '$h vyhrá a viac gólov ako ponúknutý limit'),
        'draw+under': ('50611', 'Remíza a menej gólov ako limit'),
        'draw+over': ('50612', 'Remíza a viac gólov ako limit'),
        'away+under': ('361', '$a vyhrá a počet gólov je menší ako ponuknutý limit'),
        'away+over': ('362', '$a vyhrá a viac gólov je menší ako ponuknutý limit'),
    },
    # --- basketball ---
    ('basketball', '558'): {
        'home': ('1', '$h vyhrá'),
        'draw': ('2', 'Remíza'),
        'away': ('3', '$a vyhrá'),
    },
    ('basketball', '684'): {
        'home': ('4', 'Domáci $h vyhrá v 1. polčase'),
        'draw': ('5', 'Remíza Remíza v 1. polčase'),
        'away': ('6', 'Hostia $a vyhrá v 1. polčase'),
    },
    ('basketball', '150'): {
        'over': ('50445', 'Viac Celkový počet bodov s predĺžením nad'),
        'under': ('50444', 'Menej Celkový počet bodov s predĺžením pod'),
    },
    ('basketball', '362'): {
        'over': ('50467', 'Viac Domáci tím dá viac bodov ako ponúknutý limit s predĺžením'),
        'under': ('50466', 'Menej Domáci tím dá menej bodov ako ponúknutý limit s predĺžením'),
    },
    ('basketball', '364'): {
        'over': ('50479', 'Viac Hosť dá viac bodov ako ponúknutý limit s predĺžením'),
        'under': ('50478', 'Menej Hostia dajú menej bodov ako ponúknutý limit s predĺžením'),
    },
    ('basketball', '263'): {
        'over': ('50979', 'Viac Viac bodov v 1. polčase ako ponúknutý limit'),
        'under': ('50980', 'Menej Menej bodov v 1. polčase ako ponúknutý limit'),
    },
    ('basketball', '268'): {
        'over': ('50983', 'Domacin daje vise poena u prvom poluvremenu od granice'),
        'under': ('50982', 'Domacin daje manje poena u prvom poluvremenu od granice'),
    },
    ('basketball', '273'): {
        'over': ('50985', 'Gost daje vise poena u prvom poluvremenu od granice'),
        'under': ('50984', 'Gost daje manje poena prvom poluvremenu od granice'),
    },
    ('basketball', '146'): {
        'home': ('50430', 'Handicap domáci $h vyhrá na základe handicapu'),
        'away': ('50431', 'Handicap hostia $a vyhrá na základe handicapu'),
    },
    # --- handball ---
    ('handball', '563'): {
        'home': ('1', '$h vyhrá'),
        'draw': ('2', 'Remíza'),
        'away': ('3', '$a vyhrá'),
    },
    ('handball', '686'): {
        'home': ('4', '$h vyhrá v 1. polčase'),
        'draw': ('5', 'Remíza v 1. polčase'),
        'away': ('6', '$a vyhrá v 1. polčase'),
    },
    ('handball', '615'): {
        'over': ('227', 'Celkový počet gólov bude väčší ako ponúknutý limit'),
        'under': ('228', 'Celkový počet gólov bude menší ako ponúknutý limit'),
    },
    ('handball', '620'): {
        'over': ('356', '$h dá viac gólov ako ponúknutý limit'),
        'under': ('355', '$h dá menej gólov ako ponúknutý limit'),
    },
    ('handball', '751'): {
        'over': ('358', '$a dá viac gólov ako ponúknutý limit'),
        'under': ('357', '$a dá menej gólov ako ponúknutý limit'),
    },
    ('handball', '586'): {
        '1X': ('7', 'Domáci neprehrajú $hVyhrá alebo remíza'),
        '12': ('8', 'Nebude remíza $h alebo $a vyhrá'),
        'X2': ('9', 'Hostia neprehrajú Remíza alebo $a vyhrá'),
    },
    ('handball', '653'): {
        'home+under': ('359', '$h vyhrá a počet gólov je menší ako ponúknutý limit'),
        'home+over': ('360', '$h vyhrá a viac gólov ako ponúknutý limit'),
        'draw+under': ('50611', 'Remíza & -'),
        'draw+over': ('50612', 'Remíza & +'),
        'away+under': ('361', '$a vyhrá a počet gólov je menší ako ponúknutý limit'),
        'away+over': ('362', '$a vyhrá a viac gólov je menší ako ponúknutý limit'),
    },
    # --- volleyball ---
    ('volleyball', '521'): {
        'home': ('201044', 'Domáci'),
        'away': ('201045', 'Hostia'),
    },
    # --- tabletennis ---
    ('tabletennis', '1211'): {
        'home': ('1', '$h vyhráva'),
        'away': ('3', '$a vyhráva'),
    },
    ('tabletennis', '382'): {
        'over': ('50887', 'over/under poena plus'),
        'under': ('50885', 'over/under poena minus'),
    },
}

# Fortuna handicapy s rôznym natívnym formátom mena výberu (doložené v detail fixtures):
# - 0y-04 (hádzaná): '1 +8.5' / '2 -8.5' (bez zátvoriek, R12)
# - 00-0b (futbal zápas): '{home} (+0.5)' / '{away} (-0.5)' (meno tímu so zátvorkami)
# - 00-2h, 00-37, 0w-04, 0i-06, 0i-0j, 0i-1b: '1 (+0.5)' / '2 (-0.5)' (číslo strany so zátvorkami)
_FORTUNA_HC_TEAM_PARENS = frozenset({'ufo:mtyp:00-0b'})
_FORTUNA_HC_SIDE_PARENS = frozenset({
    'ufo:mtyp:00-2h', 'ufo:mtyp:00-37', 'ufo:mtyp:0w-04',
    'ufo:mtyp:0i-06', 'ufo:mtyp:0i-0j', 'ufo:mtyp:0i-1b',
})

_SEM_FIELDS = Semantics.__dataclass_fields__.keys()
_TITLE_PLACEHOLDERS = ('{h}', '{a}', '{x}', '{x:+}', '{ab}')
_ALLOWED_FAMILIES = frozenset({
    'winner', 'btts', 'totals', 'handicap', 'double_chance', 'draw_no_bet', 'margin', 'range', 'combo',
})
_FORT_MARGIN_RE = re.compile(r'^(1\.tím|2\.tím|[12]) o ([1-9]\d*)(\+| a viac)?$')
_TIPOS_MARGIN_RE = re.compile(r'^Tím ([12]) o ([1-9]\d*)(?:-([1-9]\d*)|(\+))?$')
_RANGE_RE = re.compile(r'^(0|[1-9]\d*)(?:-(0|[1-9]\d*)|(\+))?$')
_SLASH_SPACES_RE = re.compile(r'\s*/\s*')
_DNB_CROSS_RE = re.compile(r'^(1h_|2h_|p[1-3]_|q[1-4]_)?dnb_(home|away)$')
_H2H_CROSS_RE = re.compile(r'^(1h_|2h_|p[1-3]_|q[1-4]_)?cross_(home|away|draw)$')
_PRE_TO_PERIOD = {
    '': 'match', '1h_': 'half1', '2h_': 'half2',
    'p1_': 'period1', 'p2_': 'period2', 'p3_': 'period3',
    'q1_': 'quarter1', 'q2_': 'quarter2', 'q3_': 'quarter3', 'q4_': 'quarter4',
}


def pilot_totals_risks(pair: tuple[str, str], market_types: tuple[str, str]) -> tuple[str, ...]:
    """Nezávislé veto podľa lokálnych profilov; samotný typ nikdy nepovolí pilot."""
    families = set()
    codes = []
    for book, typ in zip(pair, market_types, strict=True):
        if book in _BOOKS:
            families.add(_BOOKS[book][0])
            rule = _RULES["soccer"].get((book, typ, "totals"))
            if not rule or not rule.citation.strip():
                codes.append("settlement_scope_mismatch")
    if families:
        status = postponement_status("soccer", "totals_2.5", families)
        if status != VERIFIED:
            codes.append(f"settlement_postponement_{status}")
    return tuple(codes)


def _leg_book_ok(sport: str, leg: dict) -> tuple[bool, str | None]:
    """Overí, že noha patrí do známeho PREMATCH zdroja; vráti (ok, postponement_window)."""
    book = leg.get('bookmaker')
    if not isinstance(book, str) or book not in _BOOKS:
        return False, None
    if leg.get('source') != ('prematch-cdp' if book == 'TipsportSK' else 'prematch'):
        return False, None
    family, window = _BOOKS[book]
    if leg.get('family') != family or (book == 'Stake' and sport not in ('soccer', 'volleyball')):
        return False, None
    return True, window


def _parse_sem(raw: object, *, allow_combo: bool = True) -> Semantics | None:
    if not isinstance(raw, dict) or raw.keys() != _SEM_FIELDS:
        return None
    raw_parts = raw['parts']
    if raw['family'] == 'combo':
        if not allow_combo or not isinstance(raw_parts, (tuple, list)) or len(raw_parts) < 2:
            return None
        parts = []
        for rp in raw_parts:
            p = _parse_sem(rp, allow_combo=False)
            if p is None:
                return None
            parts.append(p)
        sem = Semantics(
            family=raw['family'], way=raw['way'], period=raw['period'], scope=raw['scope'],
            unit=raw['unit'], line=raw['line'], side=raw['side'], parts=tuple(parts),
        )
    else:
        if raw_parts not in ((), []):
            return None
        sem = Semantics(
            family=raw['family'], way=raw['way'], period=raw['period'], scope=raw['scope'],
            unit=raw['unit'], line=raw['line'], side=raw['side'], parts=(),
        )
    if type(sem.way) is not int or not isinstance(sem.scope, str) or not isinstance(sem.unit, (str, type(None))):
        return None
    if sem.problems():
        return None
    return sem


def _interval_selection(book: str, family: str, name: str, role: str) -> bool:
    iv = role_interval(role)
    if iv is None or (family == 'range' and iv[0] < 0):
        return False
    if family == 'margin':
        if book == 'FortunaSK':
            if name == '0':
                return role == '0:0'
            m = _FORT_MARGIN_RE.match(name)
            if m is None or len(m.group(2)) > 9:
                return False
            n = int(m.group(2))
            if n < 1:
                return False
            lo, hi = (n, math.inf) if m.group(3) else (n, n)
            if m.group(1).startswith('2'):
                lo, hi = -hi, -lo
            return interval_role(lo, hi) == role
        if book == 'Tipos':
            if name == 'X':
                return role == '0:0'
            m = _TIPOS_MARGIN_RE.match(name)
            if m is None or len(m.group(2)) > 9 or (m.group(3) is not None and len(m.group(3)) > 9):
                return False
            lo = int(m.group(2))
            hi = int(m.group(3)) if m.group(3) is not None else (math.inf if m.group(4) else lo)
            if lo < 1 or lo > hi:
                return False
            if m.group(1) == '2':
                lo, hi = -hi, -lo
            return interval_role(lo, hi) == role
        return False
    # family == 'range'
    if book == 'FortunaSK' and name == 'Bez gólu':
        return role == '0:0'
    if book not in ('FortunaSK', 'Tipos', 'NikeSK'):
        return False
    m = _RANGE_RE.match(name)
    if m is None or len(m.group(1)) > 9 or (m.group(2) is not None and len(m.group(2)) > 9):
        return False
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) is not None else (math.inf if m.group(3) else lo)
    if lo > hi:
        return False
    return interval_role(lo, hi) == role


def _combo_selection(book: str, typ: str, name: str, role: str, sem: Semantics,
                     home: str, away: str, combo_line: float | None) -> bool:
    rparts = role.split('+')
    if len(rparts) != len(sem.parts):
        return False
    if book == 'TipsportSK' and typ == 'WINNER_AND_BOTH_SHOOT_GOAL-1/1':
        return name == {
            'home+yes': f'{home} vyhrá ale dostane gól', 'home+no': f'{home} vyhrá s čistým kontom',
            'away+yes': f'{away} vyhrá ale dostane gól', 'away+no': f'{away} vyhrá s čistým kontom',
            'draw+yes': 'Remíza a každý tím dá gól', 'draw+no': 'Remíza bez gólov',
        }.get(role)
    if book == 'FortunaSK':
        w = {'home': '1', 'draw': 'X' if typ == 'ufo:mtyp:0w-0c' else '0', 'away': '2'}
        b_ok = {'yes': ('Áno', 'Ano'), 'no': ('Nie',)}
        ts = {'over': '+', 'under': '-'}
        if typ in ('ufo:mtyp:00-1l', 'ufo:mtyp:0w-0c') and len(rparts) == 2:
            return w.get(rparts[0]) is not None and ts.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]}/{ts[rparts[1]]} {combo_line}')
        if typ == 'ufo:mtyp:00-20' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and ts.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]}/{ts[rparts[1]]}')
        if typ == 'ufo:mtyp:00-1n' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and w.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]}/{w[rparts[1]]}')
        if typ in ('ufo:mtyp:00-1j', 'ufo:mtyp:00-2q') and len(rparts) == 2:
            return w.get(rparts[0]) is not None and name in {
                f'{w[rparts[0]]}/{b}' for b in b_ok.get(rparts[1], ())}
        if typ == 'ufo:mtyp:00-1k' and len(rparts) == 2:
            return ts.get(rparts[0]) is not None and name in {
                f'{b}/{ts[rparts[0]]} {combo_line}' for b in b_ok.get(rparts[1], ())}
        if typ == 'ufo:mtyp:00-26' and len(rparts) == 2:
            return name in {f'{b0}/{b1}' for b0 in b_ok.get(rparts[0], ()) for b1 in b_ok.get(rparts[1], ())}
        if typ == 'ufo:mtyp:00-2v' and len(rparts) == 3:
            return (w.get(rparts[0]) is not None and w.get(rparts[1]) is not None
                    and ts.get(rparts[2]) is not None
                    and name == f'{w[rparts[0]]}/{w[rparts[1]]} a {ts[rparts[2]]}{combo_line}')
        return False
    if book == 'Tipos':
        norm = _SLASH_SPACES_RE.sub(' / ', name)
        w = {'home': 'Tím 1', 'draw': 'X', 'away': 'Tím 2'}
        tl = {'over': f'nad ({combo_line})', 'under': f'pod ({combo_line})'}
        tc = {'over': f'Nad ({combo_line})', 'under': f'Pod ({combo_line})'}
        bl = {'yes': 'áno', 'no': 'nie'}
        bc = {'yes': 'Áno', 'no': 'Nie'}
        if typ in ('44', '248') and len(rparts) == 2:
            return w.get(rparts[0]) is not None and tl.get(rparts[1]) is not None and (
                norm == f'{w[rparts[0]]} a {tl[rparts[1]]}')
        if typ == '46' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and w.get(rparts[1]) is not None and (
                norm == f'{w[rparts[0]]} / {w[rparts[1]]}')
        if typ in ('42', '77') and len(rparts) == 2:
            return w.get(rparts[0]) is not None and bl.get(rparts[1]) is not None and (
                norm == f'{w[rparts[0]]} / {bl[rparts[1]]}')
        if typ == '43' and len(rparts) == 2:
            return tc.get(rparts[0]) is not None and bl.get(rparts[1]) is not None and (
                norm == f'{tc[rparts[0]]} a {bl[rparts[1]]}')
        if typ == '57' and len(rparts) == 2:
            return bc.get(rparts[0]) is not None and bl.get(rparts[1]) is not None and (
                norm == f'{bc[rparts[0]]} / {bl[rparts[1]]}')
        if typ in ('484', '485') and len(rparts) == 3:
            return (w.get(rparts[0]) is not None and w.get(rparts[1]) is not None
                    and tl.get(rparts[2]) is not None
                    and norm == f'{w[rparts[0]]} / {w[rparts[1]]} a {tl[rparts[2]]}')
        return False
    if book == 'Synottip':
        w1 = {'home': 'Tím 1', 'draw': 'Remíza', 'away': 'Tím 2'}
        w2 = {'home': 'Tím 1', 'draw': 'remíza', 'away': 'Tím 2'}
        tl = {'over': f'nad ({combo_line})', 'under': f'pod ({combo_line})'}
        if typ in ('44', '248') and len(rparts) == 2:
            return w1.get(rparts[0]) is not None and tl.get(rparts[1]) is not None and (
                name == f'{w1[rparts[0]]} / {tl[rparts[1]]}')
        if typ == '46' and len(rparts) == 2:
            return w1.get(rparts[0]) is not None and w2.get(rparts[1]) is not None and (
                name == f'{w1[rparts[0]]} / {w2[rparts[1]]}')
        if typ in ('484', '485') and len(rparts) == 3:
            return (w1.get(rparts[0]) is not None and w2.get(rparts[1]) is not None
                    and tl.get(rparts[2]) is not None
                    and name == f'{w1[rparts[0]]} / {w2[rparts[1]]} a {tl[rparts[2]]}')
        return False
    if book == 'NikeSK':
        w = {'home': home, 'draw': 'remíza', 'away': away}
        tl = {'over': f'viac ako {combo_line}', 'under': f'menej ako {combo_line}'}
        bl = {'yes': 'áno', 'no': 'nie'}
        if typ == '115' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and w.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]} / {w[rparts[1]]}')
        if typ == '3128' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and tl.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]} / {tl[rparts[1]]}')
        if typ == '810' and len(rparts) == 2:
            return w.get(rparts[0]) is not None and bl.get(rparts[1]) is not None and (
                name == f'{w[rparts[0]]} / {bl[rparts[1]]}')
        if typ == '3731' and len(rparts) == 2:
            return tl.get(rparts[0]) is not None and bl.get(rparts[1]) is not None and (
                name == f'{bl[rparts[1]]} / {tl[rparts[0]]}')
        return False
    return False


def _selection(sport: str, leg: dict, sem: Semantics, home: str, away: str,
               combo_line: float | None = None) -> bool:
    book, typ, role = leg['bookmaker'], leg['type_id'], leg['outcome']
    name = ' '.join(leg['selection_name'].split())
    if book == 'MonacoBetSK':
        if sem.family == 'combo':
            spec = f'total={combo_line}' if combo_line is not None else 'NULL'
        elif sem.family == 'winner' and sem.period in ('set1', 'set2', 'set3'):
            spec = f'setnr={sem.period[-1]}'
        elif sport == 'basketball' and typ in ('378', '871', '872'):
            spec = f'quarternr={sem.period[-1]},total={sem.line}'
        elif sport == 'soccer' and typ == '156':
            spec = 'variant=sr:exact_goals:3+'
        elif sem.line is None:
            spec = 'NULL'
        elif sem.family == 'handicap':
            spec = f'hcp={sem.line}'
        else:
            spec = f'total={sem.line}'
        if leg['market_id'] != f'{typ}:{spec}':
            return False
        want = (_PERIX.get((sport, typ)) or {}).get(role)
        return want is not None and (leg['selection_id'], name) == want
    if sem.family == 'combo':
        return _combo_selection(book, typ, name, role, sem, home, away, combo_line)
    if sem.family == 'winner':
        if book == 'Tipos':
            return name == {'home': '1', 'draw': 'X', 'away': '2'}.get(role)
        if book in ('FortunaSK', 'Synottip') or typ == 'WINNER_WHOLE_MATCH':
            return name == {'home': '1', 'draw': '0', 'away': '2'}.get(role)
        draw = {'Stake': 'Draw', 'TipsportSK': 'Remíza', 'NikeSK': 'remíza'}.get(book)
        return name == {'home': home, 'draw': draw, 'away': away}.get(role)
    if sem.family == 'btts':
        return name.lower() == {'yes': 'áno', 'no': 'nie'}.get(role)
    if sem.family == 'double_chance':
        if book == 'TipsportSK':
            return name == {'1X': f'Neprehra {home}', 'X2': f'Neprehra {away}', '12': 'Nebude remíza'}.get(role)
        if book == 'FortunaSK':
            return name == {'1X': '10', 'X2': '02', '12': '12'}.get(role)
        return role in ('1X', 'X2', '12') and name == role
    if sem.family == 'draw_no_bet':
        if book == 'NikeSK':
            return name == {'home': home, 'away': away}.get(role)
        return False
    if sem.family in ('margin', 'range'):
        if book == 'NikeSK':
            labels = ('0-1', '2-3', '4-6', '7+') if typ == '3727' else ('0', '1', '2', '3', '4', '5', '6+')
            if leg['selection_name'] not in labels:
                return False
        return _interval_selection(book, sem.family, name, role)
    if sem.family == 'handicap':
        if sem.way == 3:
            ab = f'{int(sem.line)}:0' if sem.line > 0 else f'0:{int(-sem.line)}'
            if book == 'FortunaSK':
                return name == {'home': '1', 'draw': '0', 'away': '2'}.get(role)
            if book == 'Synottip':
                return name == {'home': 'Tím 1', 'draw': 'Remíza', 'away': 'Tím 2'}.get(role)
            if book == 'Tipos':
                return name == {'home': f'Tím 1({ab})', 'draw': f'X ({ab})', 'away': f'Tím 2 ({ab})'}.get(role)
            return False
        signed = sem.line if role == 'home' else -sem.line
        if book in ('NikeSK', 'TipsportSK') or (book == 'FortunaSK' and typ == 'ufo:mtyp:0m-01'):
            team = home if role == 'home' else away
            return name == f'{team} {signed:+}'
        if book == 'Tipos' and typ == '24' and role == 'home' and signed % 1 == 0:
            # Len futbalový dvojčiarový trh má dva zápisy celej čiary. Typ 182 nikdy nezaokrúhľuj.
            return name in (f'Tím 1 ({int(signed):+})', f'Tím 1 ({int(signed):+}.0)')
        if book in ('Tipos', 'Synottip'):
            team = 'Tím 1' if role == 'home' else 'Tím 2'
            return name == f'{team} ({signed:+})'
        if book == 'FortunaSK':
            if typ in _FORTUNA_HC_TEAM_PARENS:
                team = home if role == 'home' else away
                return name == f'{team} ({signed:+})'
            team = '1' if role == 'home' else '2'
            if typ in _FORTUNA_HC_SIDE_PARENS:
                return name == f'{team} ({signed:+})'
            return name == f'{team} {signed:+}'
        return False
    if book in ('Tipos', 'Synottip'):
        return name == f"{'Nad' if role == 'over' else 'Pod'} ({sem.line})"
    if book == 'TipsportSK':
        return ((sport != 'soccer' or typ != 'ASIAN_TOTAL-1/1' or leg.get('tipsport_total_pair') is True)
                and leg['selection_name'] == f"{'Viac' if role == 'over' else 'Menej'} ako {sem.line}")
    return name.lower() == f"{'viac' if role == 'over' else 'menej'} ako {sem.line}"


def _participants(leg):
    return [' '.join(t.split()) for t in leg['event_name'].replace(' – ', ' - ').split(' - ')]


def _proof(sport: str, leg: object, *, soccer_step: bool = False):
    if not isinstance(leg, dict):
        return None
    ok, _ = _leg_book_ok(sport, leg)
    if not ok:
        return None
    if not all(isinstance(leg.get(k), str) and leg[k].strip() for k in (
            'type_id', 'fixture', 'market_id', 'selection_id', 'event_name', 'market_name', 'selection_name', 'outcome')):
        return None
    sem = _parse_sem(leg.get('semantics'))
    if sem is None or sem.family not in _ALLOWED_FAMILIES:
        return None
    # Porovnanie názvu pod/hostia nie je dôkazom ľubovoľnej neznámej roly.
    if leg.get('native_role', leg['outcome']) != leg['outcome']:
        return None
    if not sem.role_ok(leg['outcome']):
        return None
    combo_line: float | None = None
    ab = ''
    if sem.family == 'combo':
        t_lines: set[float] = set()
        for p in sem.parts:
            if p.parts != () or p.scope != 'regulation' or p.side is not None:
                return None
            if p.family == 'winner':
                if p.way != 3:
                    return None
            elif p.family == 'totals':
                if type(p.line) not in (float, int) or not math.isfinite(p.line) or p.line <= 0 or p.line % 1 != 0.5:
                    return None
                t_lines.add(float(p.line))
            elif p.family != 'btts':
                return None
        if len(t_lines) > 1:
            return None
        combo_line = next(iter(t_lines)) if t_lines else None
    elif sem.family == 'handicap' and sem.way == 3:
        if (sem.scope != 'regulation' or type(sem.line) not in (float, int)
                or not math.isfinite(sem.line) or not float(sem.line).is_integer() or sem.line == 0):
            return None  # 3-way EH len nenulová celá čiara v riadnom čase
        ab = f'{int(sem.line)}:0' if sem.line > 0 else f'0:{int(-sem.line)}'
    elif sem.line is not None:
        if type(sem.line) not in (float, int) or not math.isfinite(sem.line):
            return None
        if leg['bookmaker'] == 'Tipos' and sem.family == 'handicap' and leg['outcome'] == 'home':
            if sport == 'basketball' and leg['type_id'] == '182':
                if not (sem.way == 2 and sem.period == 'match' and sem.scope == 'overtime'
                        and sem.unit == 'points' and sem.line % 1 == 0.5 and _signed(sport, 'tipos_182_home')):
                    return None
            elif not (soccer_step and sport == 'soccer' and leg['type_id'] == '24' and sem.line and sem.line % 1 == 0):
                return None  # 11/8/d sa pri +0,5 pre domácich prekrýva
        elif sem.line % 1 != 0.5:
            return None
        if sem.family == 'totals' and sem.line <= 0:
            return None
    key, _ = engine_market(sport, sem)
    if not key:
        return None
    if sem.family == 'combo':
        sub_keys = combo_parts(key)
        if not sub_keys:
            return None
        base = 'x:' + '&'.join(p.rsplit('_', 1)[0] if parse(p).line is not None else p for p in sub_keys)
    else:
        base = key if sem.line is None else key.rsplit('_', 1)[0]
    rule = _RULES.get(sport, {}).get((leg['bookmaker'], leg['type_id'], base))
    if not rule or not rule.citation.strip():
        return None
    teams = _participants(leg)
    if len(teams) != 2 or not all(teams) or teams[0].casefold() == teams[1].casefold():
        return None
    title = ' '.join(leg['market_name'].split()).replace(' :', ':')
    x_val = combo_line if sem.family == 'combo' else sem.line
    want_title = (
        rule.title.format(h=teams[0], a=teams[1], x=x_val, ab=ab)
        if any(tok in rule.title for tok in _TITLE_PLACEHOLDERS) else rule.title
    )
    if title != want_title or not _selection(sport, leg, sem, *teams, combo_line=combo_line):
        return None
    return key, sem


def _axis_dim(sport: str, key: str) -> tuple | None:
    dim = axis_dim(sport, key)
    if dim is None and sport == 'soccer':
        mk = parse(key)
        if mk.family == 'dc' and mk.period in ('match', 'half1', 'half2') and not mk.unit and not mk.side:
            return ('margin', mk.period, '', '')
    return dim


def _cross_proven_dim(sport: str, key: str, *, allow_soccer_h2h: bool = False) -> tuple | None:
    dim = _axis_dim(sport, key)
    if dim is None and allow_soccer_h2h and sport == 'soccer':
        mk = parse(key)
        if mk.family == 'h2h' and mk.period in ('match', 'half1', 'half2') and not mk.unit and not mk.side:
            return ('margin', mk.period, '', '')
    return dim


def _cross_specs(sport: str, market: str) -> tuple[str, list[tuple[str, str]] | None, bool]:
    sp = SPORTS.get(sport)
    m = _DNB_CROSS_RE.match(market)
    if m:
        if sp is None or not sp.draw:
            return 'dnb', None, False
        pre, side = m.group(1) or '', m.group(2)
        if _PRE_TO_PERIOD[pre] not in sp.periods:
            return 'dnb', None, False
        dc_out = 'X2' if side == 'home' else '1X'
        return 'dnb', [(f'{pre}dnb', side), (f'{pre}dc', dc_out)], True
    m = _H2H_CROSS_RE.match(market)
    if m:
        if sp is None or not sp.draw:
            return 'cross', None, False
        pre, side = m.group(1) or '', m.group(2)
        if _PRE_TO_PERIOD[pre] not in sp.periods:
            return 'cross', None, False
        h2h_key = f'{pre}h2h' if pre else ('h2h_regtime' if sp.overtime else 'h2h')
        dc_out = {'home': 'X2', 'away': '1X', 'draw': '12'}[side]
        return 'cross', [(h2h_key, side), (f'{pre}dc', dc_out)], True
    if sport in ('basketball', 'icehockey', 'soccer', 'handball', 'volleyball') and market.count('~') == 1 and '=' not in market:
        left, right = market.split('~')
        a, b = parse(left), parse(right)
        if (a.line is not None and b.line is not None and a.line % 1 == b.line % 1 == 0.5
                and left.rsplit('_', 1)[0] == right.rsplit('_', 1)[0]):
            # Pre rovnakú os dáva prekrytie len vyššie H doma alebo nižšie O.
            if a.family == b.family == 'ah' and a.line > b.line:
                return 'middle', [(left, 'home'), (right, 'away')], True
            if a.family == b.family == 'totals' and a.line < b.line:
                return 'middle', [(left, 'over'), (right, 'under')], True
    if sport == 'soccer' and market.startswith('ah_') and '~' in market and '=' not in market:
        upper, _, lower = market.partition('~')
        a, b = parse(upper), parse(lower)
        if (a.family == b.family == 'ah' and a.line is not None and b.line is not None
                and a.line % 1 == 0 and b.line == a.line - 0.5):
            # Pri d = −H vracia prvá noha vklad, druhá už vyhráva naplno.
            return 'step', [(upper, 'home'), (lower, 'away')], True
        return 'step', None, False
    if '~' in market and '=' in market:
        parts = market.split('~')
        if not (2 <= len(parts) <= 4):
            return 'axis', None, False
        specs: list[tuple[str, str]] = []
        for p in parts:
            mk_s, sep, out_s = p.rpartition('=')
            if not sep or not mk_s or not out_s:
                return 'axis', None, False
            specs.append((mk_s, out_s))
        if len(set(specs)) != len(specs) or {parse(mk_s).family for mk_s, _ in specs} == {'dc'}:
            return 'axis', specs, False
        dims = [_axis_dim(sport, mk_s) for mk_s, _ in specs]
        if any(d is None for d in dims) or len(set(dims)) != 1:
            return 'axis', specs, False
        ivs = [leg_interval(mk_s, out_s) for mk_s, out_s in specs]
        if any(iv is None for iv in ivs) or not covers(ivs, count=(dims[0][0] == 'count')):
            return 'axis', specs, False
        return 'axis', specs, True
    return '', None, False


def _opposite_sides(legs, proofs) -> bool:
    # Identitu overuje publication.validate. Zjavne obrátené strany sa nedajú
    # porovnávať ani pri samostatnom prepočte historických nôh.
    if not any(p and (p[1].side or p[1].family not in ('totals', 'btts')) for p in proofs):
        return False
    home, away = set(), set()
    for leg, proof in zip(legs, proofs):
        if proof:
            h, a = _participants(leg)
            home.add(h.casefold())
            away.add(a.casefold())
    return not home.isdisjoint(away)


def _completed_cross(sport: str, market: str, legs, *, all_known: bool) -> str:
    kind, specs, axis_ok = _cross_specs(sport, market)
    if not kind:
        return UNVERIFIED
    proofs = [_proof(sport, leg, soccer_step=kind == 'step' and axis_ok) for leg in legs]
    proven = [(leg, p[0], p[1]) for leg, p in zip(legs, proofs) if p is not None]
    # Monotónnosť nezlučiteľnosti PRVÁ (pred all_known / all(proofs)):
    # akékoľvek dve doložené nohy na odlišnej osi/úseku alebo doložená noha s nesprávnym trhom
    # pre svoju pozíciu VŽDY vrátia INCOMPATIBLE – aj s neoverenou 3. nohou.
    allow_sh = kind == 'cross'
    proven_dims = [_cross_proven_dim(sport, pk, allow_soccer_h2h=allow_sh) for _, pk, _ in proven]
    opposite = _opposite_sides(legs, proofs)
    # Pri obrátenom poradí tímov porovnaj strany cez swapped_key nižšie.
    if kind != 'middle' and None in proven_dims:
        return INCOMPATIBLE
    if len(set(proven_dims)) > 1 and not (opposite and axis_ok and kind in ('middle', 'axis')):
        return INCOMPATIBLE
    if axis_ok and specs:
        allowed_keys = {ek for ek, _ in specs}
        if opposite:
            # Dve nohy s rovnakým poradím účastníkov sa nedajú otočiť nezávisle.
            orientations = {}
            for leg, pk, _ in proven:
                role = leg['outcome']
                direct = (pk, role) in specs
                swapped = (swapped_key(pk), swapped_outcome(pk, role)) in specs
                if not direct and not swapped:
                    return INCOMPATIBLE
                if direct != swapped:
                    order = tuple(t.casefold() for t in _participants(leg))
                    if orientations.setdefault(order, direct) != direct:
                        return INCOMPATIBLE
            return UNVERIFIED
        for leg, pk, _ in proven:
            if pk not in allowed_keys:
                return INCOMPATIBLE
            slot_keys = {ek for ek, eo in specs if eo == leg['outcome']}
            if slot_keys and pk not in slot_keys:
                return INCOMPATIBLE
    if not axis_ok or not specs or not all_known or not all(proofs):
        return UNVERIFIED
    if sport == 'basketball' and kind != 'middle' and any(
            leg['bookmaker'] == 'Tipos' and leg['type_id'] == '182' and leg['outcome'] == 'home' for leg in legs):
        return UNVERIFIED  # R44 nepovoľuje všeobecné kombinácie osí.
    if kind != 'step' and any(leg['bookmaker'] == 'Tipos' and leg['type_id'] == '24' for leg in legs):
        return UNVERIFIED  # schválený iba rovnaký RT handicap alebo presný schod nižšie
    if kind == 'step' and {(leg['bookmaker'], leg['type_id'], leg['outcome']) for leg in legs} != {
            ('Tipos', '24', 'home'), ('NikeSK', '458', 'away')}:
        return UNVERIFIED
    for i, leg in enumerate(legs):
        for other in legs[:i]:
            if leg['bookmaker'] == other['bookmaker'] and (
                    leg['fixture'] != other['fixture']
                    or (leg['market_id'], leg['selection_id']) == (other['market_id'], other['selection_id'])):
                return UNVERIFIED
    if len(legs) != len(specs) or {(p[0], leg['outcome']) for leg, p in zip(legs, proofs)} != set(specs):
        return UNVERIFIED
    return VERIFIED


def _completed(sport: str, market: str, legs, *, all_known: bool) -> str:
    if not isinstance(market, str) or not market or '~' in market or market.startswith('crossot_'):
        return UNVERIFIED
    proofs = [_proof(sport, leg) for leg in legs]
    proven = [p for p in proofs if p is not None]
    # Monotónnosť nezlučiteľnosti (BUG-04 ekvivalent v 2-úrovňovom vyhodnotení):
    # ak sa dve doložené nohy na jednom trhu/kombinácii rozchádzajú vo význame/čiare,
    # výsledok je VŽDY INCOMPATIBLE – aj keď iná noha nemá dôkaz alebo je z inej stávkovky.
    keys = {k for k, _ in proven}
    if _opposite_sides(legs, proofs):
        # Prehodenie vysvetľuje rozdiel znamienka/strany, nie rozdiel veľkosti čiary.
        for i, p in enumerate(proofs):
            if not p:
                continue
            for j in range(i):
                q = proofs[j]
                if q and p[0] != q[0] and (p[0] != swapped_key(q[0]) or not _opposite_sides(
                        (legs[i], legs[j]), (p, q))):
                    return INCOMPATIBLE
        return UNVERIFIED
    if len(keys) > 1:
        return INCOMPATIBLE
    if not all_known or not all(proofs):
        return UNVERIFIED
    if len(legs) >= 3:
        for i, leg in enumerate(legs):
            for other in legs[:i]:
                if leg['bookmaker'] == other['bookmaker'] and (
                        leg['fixture'] != other['fixture'] or leg['market_id'] != other['market_id']
                        or leg['selection_id'] == other['selection_id']):
                    return UNVERIFIED
    key, sem = proofs[0]
    if sem.family == 'combo':
        roles = combo_outcomes(market)
        if not roles:
            return UNVERIFIED
    elif sem.family in ('double_chance', 'draw_no_bet', 'margin', 'range'):
        return UNVERIFIED
    else:
        roles = ('home', 'draw', 'away') if sem.way == 3 else ('home', 'away')
        if sem.family == 'totals':
            roles = ('over', 'under')
        elif sem.family == 'btts':
            roles = ('yes', 'no')
    if key != market or len(legs) != len(roles) or {leg['outcome'] for leg in legs} != set(roles):
        return UNVERIFIED
    return VERIFIED


def completed_verdict(legs, tiers, *coarse):
    """Konflikt má prednosť; neúplný rodinný profil nenahrádza natívny dôkaz."""
    if INCOMPATIBLE in coarse or tiers['completed'] == INCOMPATIBLE:
        return INCOMPATIBLE
    if not all(isinstance(leg, dict) and isinstance(leg.get('family'), str)
               and COMPLETED_SOURCES.get(leg['family']) for leg in legs):
        return UNVERIFIED
    return tiers['completed']


def _signed(sport: str, scope: str) -> bool:
    rec = SIGNOFFS.get((sport, scope), {})
    return bool(rec.get('completed_only') and rec.get('approved_by') and rec.get('approved_at') and rec.get('citation'))


def settlement_tiers(sport: str, market: str, legs) -> dict[str, str]:
    """Dôkaz pre všetky natívne nohy vrátane kombinácií, nezávislý od odkladu."""
    result = {'completed': UNVERIFIED, 'postponement': UNVERIFIED}
    if not isinstance(legs, (list, tuple)) or not isinstance(sport, str) or not isinstance(market, str) or not market:
        return result
    is_combo = market.startswith('x:')
    is_cross = (not market.startswith('crossot_') and (
        '~' in market
        or bool(_DNB_CROSS_RE.match(market))
        or bool(_H2H_CROSS_RE.match(market))
    ))
    if is_combo:
        if not (2 <= len(legs) <= 18):
            return result
    elif is_cross:
        if not (2 <= len(legs) <= 4):
            return result
    elif len(legs) not in (2, 3):
        return result
    if sport not in _RULES:
        return result
    families = set()
    books = set()
    all_known = True
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get('bookmaker'), str):
            # Chýbajúci dôkaz nesmie prekryť rozpor dvoch iných nôh.
            # Ponechaj pozíciu v legs: neúplný trh sa nikdy nesmie overiť.
            all_known = False
            continue
        books.add(leg['bookmaker'])
        ok, _ = _leg_book_ok(sport, leg)
        if not ok:
            all_known = False
            continue
        families.add(leg['family'])
    if len(books) < 2:
        return result
    if is_cross:
        result['completed'] = _completed_cross(sport, market, legs, all_known=all_known)
    else:
        result['completed'] = _completed(sport, market, legs, all_known=all_known)
    status = postponement_status(sport, market, families)
    if status == 'different' or (all_known and result['completed'] == VERIFIED):
        result['postponement'] = status
    # SIGNOFF platí až po úplnom natívnom dôkaze; neprebije konflikt ani nevynúti rodinný profil.
    if result['completed'] == VERIFIED and sport in ('basketball', 'icehockey', 'soccer', 'handball', 'volleyball'):
        if not _signed(sport, 'native_label'):
            result['completed'] = UNVERIFIED
    return result

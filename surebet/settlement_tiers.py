"""R12+: porovnanie výplat pri riadnom dohraní, zvlášť odklad. Nie publikačný gate.

Predpoklad: totožný zápas v pôvodnom formáte a poradí, platné stávky.
Dôkaz: oficiálne herné plány citované v repozitári (`surebet/settlement_rules.py`,
`surebet/bookmakers/*/mapping.py`, `surebet/bookmakers/monacobet/INTEGRATION.md`,
`docs/`) + uložené natívne fixtures (`surebet/*/fixtures/`). Neznámy typ sa nededí
z rodiny trhu ani od inej stávkovky. Výnimky (skreč, golden set, zmena formátu,
prerušenie, odklad) nemožno preniesť z pravidiel riadneho dohrania.
"""
from __future__ import annotations

from dataclasses import dataclass

from .ingestion.contract import Semantics
from .ingestion.semantics import engine_market
from .settlement import INCOMPATIBLE, UNVERIFIED, VERIFIED


@dataclass(frozen=True, slots=True)
class TierRule:
    """Doložené pravidlo riadneho dohrania pre (šport, stávkovka, type_id, základ trhu)."""
    title: str       # presná natívna šablóna `market_name` ({h}, {a}, {x}, {x:+})
    citation: str    # presný článok oficiálneho herného plánu + cesta v repozitári + fixture


# Rodina a preukázaná hranica pre odklad bežného časovo ohraničeného zápasu.
# Fortuna §14.1 (D+1); TIPOS čl. 14/9 (D+2); Niké §14.1 (24h); PERIX čl. 7.1 (12h);
# Tipsport §14.1 (12h); Stake 48h (len soccer/volleyball); SYNOTtip §13.1 f vs §14.1
# nejednoznačné (None). Zhoda jednej hranice nestačí -> postponement NIKDY nie je
# samovoľne „verified“ bez doloženého prerušenia/zmeny dejiska.
_BOOKS: dict[str, tuple[str, str | None]] = {
    'FortunaSK': ('Fortuna', 'D+1'),
    'Tipos': ('Tipos', 'D+2'),
    'NikeSK': ('Nike', '24h'),
    'MonacoBetSK': ('PERIX', '12h'),
    'TipsportSK': ('Tipsport', '12h'),
    'Synottip': ('Synottip', None),
    'Stake': ('Stake', '48h'),
}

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
    "HP FORTUNA SK (ÚRHH 000884/2025) §15.2 výslovná OT ponuka "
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
    "HP Niké (ÚRHH 000836/2026) §15.1 výslovná OT ponuka "
    "[surebet/bookmakers/nike/mapping.py:173-176; fixtures/prematch-extra.json.gz]"
)
_C_NIKE_SET = (
    "HP Niké (ÚRHH 000836/2026) §15.1 (bez predĺženia/zlatého setu v 1.-3. sete) "
    "[surebet/bookmakers/nike/mapping.py:112-116,155-157,210-216; fixtures/prematch-extra.json.gz]"
)
_C_TIPOS_RT = (
    "HP TIPOS (ÚRHH 000350/2026 + dod. 000632/2026) čl. 11/6, čl. 11/e,h, čl. 14/2a, 14/7 "
    "[surebet/settlement_rules.py:44-49; surebet/bookmakers/tipos/mapping.py:44-51; fixtures/events_*.json.gz]"
)
_C_TIPOS_OT = (
    "HP TIPOS (ÚRHH 000350/2026) čl. 11/14 výslovná OT ponuka "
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
    "HP PERIX (ÚRHH 2026 + dod. č. 2) čl. 2.1.8 ods. 2, čl. 7 bod 3, čl. 7.1 (xii) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:51-56; mapping.py:12-113; fixtures/{detail,indoor,overview,labels}.json]"
)
_C_PERIX_HC = (
    "HP PERIX (ÚRHH 2026 + dod. č. 2) čl. 7 bod 3, čl. 7.1 (xii), (xv) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:54; mapping.py:12-13,58-59; fixtures/{detail,labels}.json]"
)
_C_PERIX_OT = (
    "HP PERIX (ÚRHH 2026 + dod. č. 2) čl. 7 bod 3 výslovná OT ponuka "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:56; mapping.py:61,83-94; fixtures/{indoor,labels}.json]"
)
_C_PERIX_TT = (
    "HP PERIX (ÚRHH 2026 + dod. č. 2) čl. 2.1.8, čl. 7 (stolný tenis bez pevného času) "
    "[surebet/bookmakers/monacobet/INTEGRATION.md:57; mapping.py:120-125; fixtures/{overview,labels}.json]"
)
_C_TIPS_RT = (
    "HP Tipsport SK §15.2 (riadny čas, 3-cestný výsledok 1/0/2) "
    "[surebet/settlement_tiers.py R12; surebet/bookmakers/tipsport/mapping.py:98-100,198-199; cdp_source.py:867]"
)
_C_STAKE_SOCCER = (
    "Stake Soccer 1x2 R12 overené (iné športy/trhy Stake ostávajú neoverené) "
    "[surebet/settlement_tiers.py R12; surebet/bookmakers/stake/mapping.py:15,68-69,91]"
)

# ZÁMERNÉ VYLÚČENIA (ostávajú UNVERIFIED, nikdy sa nepropagujú):
# - Celé a štvrťové čiary (.0, .25, .75): rozdielny push/void/split-stake.
# - TIPOS handicapy (24/68/85/101/113..115/182/189..192/3/175/9/196/265/279/692): rozpor čl. 11/8/d pri +0,5.
# - TIPOS tímové gólové súčty (27/28/70/71/90/91/430..442): čl. 14/7a vlastné góly.
# - Basketbal 2-way OT víťaz (h2h): zápas môže skončiť remízou bez predĺženia (dvojzápas).
# - Basketbal 2. polčas / 4. štvrtina a SYNOTtip 182 OT handicap: neisté započítanie predĺženia.
# - Hokej OT/SO (do rozhodnutia / vrátane nájazdov): rozdielny rozhodujúci nájazd (Niké §14/6, Fortuna §13.1.k).
# - Volejbal celozápasové trhy: zlatý set (Niké mapping.py:114-117,206-208).
# - Tenis gemy/sety totals/handicap: super-tiebreak nie je zjednotene doložený v HP (TIPOS/Fortuna vs Niké §14/5).
# - Stake mimo futbal 1x2, Tipsport 2-way a polčasy, e-športy, Fortuna športy bez uloženého detail fixture.
_RULES: dict[str, dict[tuple[str, str, str], TierRule]] = {
    'handball': {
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
        # --- rt_ah (.5 len; bez TIPOS 24 pre čl. 11/8/d) ---
        ('NikeSK', '409', 'rt_ah'): TierRule('Handicap', _C_NIKE_HC),
        ('FortunaSK', 'ufo:mtyp:0y-04', 'rt_ah'): TierRule('Handicap v zápase {x}', _C_FORT_HC),
        ('Synottip', '24', 'rt_ah'): TierRule('Handicap', _C_SYNOT_HC),
    },
    'basketball': {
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
    },
    'icehockey': {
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
        ('FortunaSK', 'ufo:mtyp:0w-08', 'away_rt_totals'): TierRule(
            '{a} počet gólov v zápase {x}', f"{_C_FORT_RT}; surebet/fortuna/fixtures/detail_1xn-022.json"),
        ('NikeSK', '622', 'away_rt_totals'): TierRule('{h} - {a}: {a} počet gólov', _C_NIKE_RT),
        ('MonacoBetSK', '624', 'away_rt_totals'): TierRule('Away total', _C_PERIX_RT),
        # --- rt_ah (60 min, .5 len; bez TIPOS 24) ---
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
    },
    'soccer': {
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
        # --- ah / 1h_ah / 2h_ah (.5 len; bez TIPOS 24/68/85 pre čl. 11/8/d) ---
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
        # --- h2h / set1_h2h / set2_h2h (riadne dohrané; bez gemov/setov pre super-tiebreak; odklad unverified) ---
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
        # --- set1/set2/set3 víťaz + set1 body (.5): zlatý set ich nikdy nemôže ovplyvniť ---
        ('NikeSK', '217', 'set1_h2h'): TierRule('1.set', _C_NIKE_SET),
        ('Tipos', '6', 'set1_h2h'): TierRule('1. set - Víťaz', _C_TIPOS_SET),
        ('NikeSK', '218', 'set2_h2h'): TierRule('2.set', _C_NIKE_SET),
        ('Tipos', '6', 'set2_h2h'): TierRule('2. set - Víťaz', _C_TIPOS_SET),
        ('NikeSK', '219', 'set3_h2h'): TierRule('3.set', _C_NIKE_SET),
        ('Tipos', '6', 'set3_h2h'): TierRule('3. set - Víťaz', _C_TIPOS_SET),
        ('NikeSK', '230', 'set1_pts_totals'): TierRule('{h} - {a}: počet bodov 1.set', _C_NIKE_SET),
        ('Tipos', '266', 'set1_pts_totals'): TierRule('1. set - Počet bodov', _C_TIPOS_SET),
    },
}

# PERIX (MonacoBetSK): (šport, bc) -> {rola: (tt_id, presný natívny text z fixtures/labels.json)}.
# Každý riadok overený proti `surebet/bookmakers/monacobet/fixtures/labels.json` a `mapping.py`.
_PERIX: dict[tuple[str, str], dict[str, tuple[str, str]]] = {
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
# - 00-2h, 00-37, 0w-04: '1 (+0.5)' / '2 (-0.5)' (číslo strany so zátvorkami)
_FORTUNA_HC_TEAM_PARENS = frozenset({'ufo:mtyp:00-0b'})
_FORTUNA_HC_SIDE_PARENS = frozenset({'ufo:mtyp:00-2h', 'ufo:mtyp:00-37', 'ufo:mtyp:0w-04'})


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


def _selection(sport: str, leg: dict, sem: Semantics, home: str, away: str) -> bool:
    book, typ, role = leg['bookmaker'], leg['type_id'], leg['outcome']
    name = ' '.join(leg['selection_name'].split())
    if book == 'MonacoBetSK':
        if sem.line is None:
            spec = 'NULL'
        elif sem.family == 'handicap':
            spec = f'hcp={sem.line}'
        else:
            spec = f'total={sem.line}'
        if leg['market_id'] != f'{typ}:{spec}':
            return False
        want = (_PERIX.get((sport, typ)) or {}).get(role)
        return want is not None and (leg['selection_id'], name) == want
    if sem.family == 'winner':
        if book == 'Tipos':
            return name == {'home': '1', 'draw': 'X', 'away': '2'}.get(role)
        if book in ('FortunaSK', 'Synottip') or typ == 'WINNER_WHOLE_MATCH':
            return name == {'home': '1', 'draw': '0', 'away': '2'}.get(role)
        draw = {'Stake': 'Draw', 'TipsportSK': 'Remíza', 'NikeSK': 'remíza'}.get(book)
        return name == {'home': home, 'draw': draw, 'away': away}.get(role)
    if sem.family == 'btts':
        return name.lower() == {'yes': 'áno', 'no': 'nie'}.get(role)
    if sem.family == 'handicap':
        signed = sem.line if role == 'home' else -sem.line
        if book == 'NikeSK':
            team = home if role == 'home' else away
            return name == f'{team} {signed:+}'
        if book == 'Synottip':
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
    return name.lower() == f"{'viac' if role == 'over' else 'menej'} ako {sem.line}"


def _proof(sport: str, leg: dict):
    ok, _ = _leg_book_ok(sport, leg)
    if not ok:
        return None
    if not all(isinstance(leg.get(k), str) and leg[k].strip() for k in (
            'type_id', 'fixture', 'market_id', 'selection_id', 'event_name', 'market_name', 'selection_name', 'outcome')):
        return None
    raw = leg.get('semantics')
    if not isinstance(raw, dict) or raw.keys() != Semantics.__dataclass_fields__.keys():
        return None
    sem = Semantics(**raw)
    if sem.parts not in ((), []) or type(sem.way) is not int or sem.family not in ('winner', 'btts', 'totals', 'handicap'):
        return None
    if sem.family == 'handicap' and sem.way != 2:
        return None  # 3-way európsky handicap sa nepovyšuje
    if sem.line is not None and (type(sem.line) not in (float, int) or sem.line % 1 != 0.5):
        return None  # iba polky: žiadna rovnosť/push ani delená výplata
    if not isinstance(sem.scope, str) or not isinstance(sem.unit, (str, type(None))):
        return None
    if sem.problems():
        return None
    key, _ = engine_market(sport, sem)
    if not key:
        return None
    base = key if sem.line is None else key.rsplit('_', 1)[0]
    rule = _RULES.get(sport, {}).get((leg['bookmaker'], leg['type_id'], base))
    if not rule:
        return None
    teams = [' '.join(t.split()) for t in leg['event_name'].replace(' – ', ' - ').split(' - ')]
    if len(teams) != 2 or not all(teams) or teams[0] == teams[1]:
        return None
    title = ' '.join(leg['market_name'].split()).replace(' :', ':')
    if title != rule.title.format(h=teams[0], a=teams[1], x=sem.line) or not _selection(sport, leg, sem, *teams):
        return None
    return key, sem


def _completed(sport: str, market: str, legs, *, all_known: bool) -> str:
    if not isinstance(market, str) or not market or '~' in market:
        return UNVERIFIED
    proofs = [_proof(sport, leg) for leg in legs]
    proven = [p for p in proofs if p is not None]
    # Monotónnosť nezlučiteľnosti (BUG-04 ekvivalent v 2-úrovňovom vyhodnotení):
    # ak sa dve doložené nohy na jednom jednoduchom trhu rozchádzajú vo význame/čiare,
    # výsledok je VŽDY INCOMPATIBLE – aj keď 3. noha nemá dôkaz alebo je z inej stávkovky.
    if len({k for k, _ in proven}) > 1:
        return INCOMPATIBLE
    if not all_known or not all(proofs):
        return UNVERIFIED
    if len(legs) == 3:
        for i, leg in enumerate(legs):
            for other in legs[:i]:
                if leg['bookmaker'] == other['bookmaker'] and (
                        leg['fixture'] != other['fixture'] or leg['market_id'] != other['market_id']
                        or leg['selection_id'] == other['selection_id']):
                    return UNVERIFIED
    key, sem = proofs[0]
    roles = ('home', 'draw', 'away') if sem.way == 3 else ('home', 'away')
    if sem.family == 'totals':
        roles = ('over', 'under')
    elif sem.family == 'btts':
        roles = ('yes', 'no')
    if key != market or len(legs) != len(roles) or {leg['outcome'] for leg in legs} != set(roles):
        return UNVERIFIED
    return VERIFIED


def settlement_tiers(sport: str, market: str, legs) -> dict[str, str]:
    """Diagnostika R11/R12+ ArbSearch._record; nemení celkový settlement ani signoff."""
    result = {'completed': UNVERIFIED, 'postponement': UNVERIFIED}
    if not isinstance(legs, (list, tuple)) or len(legs) not in (2, 3) or not isinstance(sport, str):
        return result
    if sport not in _RULES:
        return result
    windows = set()
    books = set()
    all_known = True
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get('bookmaker'), str):
            return result
        books.add(leg['bookmaker'])
        ok, window = _leg_book_ok(sport, leg)
        if not ok:
            all_known = False
            continue
        if window:
            windows.add(window)
    if len(books) < 2:
        return result
    if sport not in ('tabletennis', 'tennis') and len(windows) > 1:
        result['postponement'] = 'different'
    result['completed'] = _completed(sport, market, legs, all_known=all_known)
    return result

"""Párovanie zápasov medzi rôznymi zdrojmi dát.

Rôzne stávkovky píšu mená rôzne: "Sardo, Gabriel" vs "Gabriel Sardo",
"Boston Celtics" vs "Celtics Boston", diakritika, skratky... Táto časť
je v reálnom scanneri najviac práce. Tu je rozumný základ:
  - normalizácia (malé písmená, bez diakritiky, bez interpunkcie)
  - porovnanie zoradených slov (poradie slov nevadí)
  - zhoda času začiatku (tolerancia)
  - detekcia prehodených domácich/hostí
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from datetime import timedelta
from difflib import SequenceMatcher
from functools import lru_cache

from .markets import swapped_key
from .models import Event, Resolution

STOPWORDS = {"fc", "fk", "sk", "cf", "cfc", "ac", "afc", "bc", "as", "mfk", "msk", "ofk", "tj", "sc",
             "sv", "ssc", "us", "ud", "cd", "sd", "ca", "rc", "rcd", "calcio", "club", "esports", "team",
             "de", "la", "1", "mhk", "jhc", "mhc"}   # mhk/jhc/mhc = ruské juniorky (MHL) – obe strany ich majú
# Slová, ktoré odlišujú iný tím toho istého klubu (B-tím, juniori, ženy) – musia sedieť presne
MARKERS = {"b", "c", "ii", "iii", "u17", "u18", "u19", "u20", "u21", "u23", "w", "women", "woman", "zeny",
           "fem", "feminino", "femenino", "ladies", "res", "reserves", "youth", "academy", "juniors", "dorost"}

# ---- Párovanie v2 (11. 11. 2026), zapína MATCH_V2=1. Pôvodné pravidlá ostávajú, kým sa v2 neoverí naživo
# (/api/match-diff ukáže zápasy, ktoré by v2 spojila navyše alebo rozdelila). ----
V2_MARKERS = {"wfc", "lfc", "dff", "2"}     # Fortuna „Everton WFC – Durham LFC“, „Hammarby IF DFF“ = ženy; „Kolos Kovalivka 2“ = „… II“
V2_SAME = {"wfc": "women", "lfc": "women", "dff": "women", "2": "b"}
# „HC Slovan“ = „Slovan Bratislava“, „AD Isidro Metapan“, „Avt. Yekaterinburg“, „SKA St. Petersburg“, brazílske štáty pri kluboch
# („Londrina PR“, „Nautico PE“, „Suzano Volei SP“), „Volei/Esporte Clube“
V2_STOP = {"hc", "ad", "avt", "st", "volei", "esporte", "clube"}
# brazílsky štát VEĽKÝMI písmenami na konci názvu („Londrina PR“, „Fortaleza CE“) -> značka „zzpr“; porovnáva sa s ňou aj bez nej
# (nie stopslovo: „Ma Y.“ je čínske priezvisko, 11. 11. match_diff)
_BR_STATE = re.compile(r"\s+(PR|PE|SP|RJ|RS|MG|BA|CE|PB|RN|GO|PA|MS|MT|AL|PI|MA|SC|AM|ES|SE|RO|TO|AP|AC|RR|DF)$")
V2_CITY = {"petrohrad": "petersburg", "peterburg": "petersburg", "sanktpeterburg": "petersburg",
           "din": "dynamo", "dinamo": "dynamo", "sanghaj": "shanghai", "tajfun": "taifun"}


def _v2(v2):
    if v2 is None:
        from . import config
        return bool(getattr(config, "MATCH_V2", False))
    return bool(v2)


_SAME = {"w": "women", "woman": "women", "zeny": "women", "fem": "women", "feminino": "women",
         "femenino": "women", "ladies": "women", "res": "reserves", "ii": "b", "juniors": "youth",
         # 13. 11. 2026: ďalšie zápisy ženského / rezervného / mládežníckeho tímu, ktoré sa predtým spojili s hlavným tímom
         "frauen": "women", "fraun": "women", "damen": "women", "damy": "women", "dames": "women", "feminin": "women",
         "rezerva": "reserves", "rezervy": "reserves", "reserve": "reserves",
         "juniorka": "youth", "mladez": "youth", "mladsi": "youth", "jr": "youth",
         "amateure": "b", "amateur": "b", "castilla": "b"}


def _markers(tokens: list[str], v2: bool = False) -> set[str]:
    if v2:
        return {V2_SAME.get(t, _SAME.get(t, t)) for t in tokens if t in MARKERS or t in V2_MARKERS}
    return {_SAME.get(t, t) for t in tokens if t in MARKERS}


# Tipsport píše krajiny po česky ("Španělsko", "Česko Ž") – preklad na angličtinu ako u ostatných
# Viacslovné názvy krajín (CZ/SK, Tipsport) -> anglicky, nahrádza sa pred rozdelením na slová
COUNTRY_PHRASES = {
    "faerske ostrovy": "faroe islands", "cerna hora": "montenegro", "cierna hora": "montenegro",
    "severni irsko": "northern ireland", "severne irsko": "northern ireland",
    "bosna a hercegovina": "bosnia", "bosnia and herzegovina": "bosnia", "bosnia herzegovina": "bosnia",
    "severni makedonie": "north macedonia", "severne macedonsko": "north macedonia", "san marino": "sanmarino",
    "novy zeland": "new zealand", "jizni korea": "south korea", "juzna korea": "south korea",
    "korea republic": "south korea", "republic of korea": "south korea", "spojene arabske emiraty": "uae",
    "united arab emirates": "uae", "saudska arabie": "saudi arabia", "saudska arabia": "saudi arabia",
    "spojene staty": "usa", "united states": "usa", "jizni afrika": "south africa", "juzna afrika": "south africa",
    "pobrezi slonoviny": "ivory coast", "pobrezie slonoviny": "ivory coast", "cote d ivoire": "ivory coast",
    "kapverdy": "cape verde", "cabo verde": "cape verde", "dominikanska republika": "dominican republic",
    "trinidad a tobago": "trinidad and tobago",
}
COUNTRIES_CS = {
    "island": "iceland", "lotysko": "latvia", "rakusko": "austria", "svajciarsko": "switzerland",
    "francuzsko": "france", "taliansko": "italy", "anglicko": "england", "grecko": "greece", "bielorusko": "belarus",
    "belgicko": "belgium", "brazilia": "brazil", "australia": "australia", "gruzinsko": "georgia",
    "armensko": "armenia", "albansko": "albania", "luxembursko": "luxembourg", "kosovo": "kosovo",
    "makedonie": "north macedonia", "macedonsko": "north macedonia", "malta": "malta", "andorra": "andorra",
    "gibraltar": "gibraltar", "lichtenstejnsko": "liechtenstein", "lichtenstajnsko": "liechtenstein",
    "wales": "wales", "argentina": "argentina", "argentinie": "argentina", "uruguay": "uruguay",
    "paraguay": "paraguay", "chile": "chile", "peru": "peru", "bolivie": "bolivia", "bolivia": "bolivia",
    "venezuela": "venezuela", "kostarika": "costa rica", "jamajka": "jamaica", "panama": "panama",
    "honduras": "honduras", "salvador": "el salvador", "guatemala": "guatemala", "haiti": "haiti",
    "katar": "qatar", "irak": "iraq", "iran": "iran", "jordansko": "jordan", "libanon": "lebanon",
    "syrie": "syria", "syria": "syria", "kuvajt": "kuwait", "uzbekistan": "uzbekistan", "indie": "india",
    "india": "india", "indonesie": "indonesia", "indonezia": "indonesia", "thajsko": "thailand",
    "vietnam": "vietnam", "malajsie": "malaysia", "malajzia": "malaysia", "filipiny": "philippines",
    "senegal": "senegal", "ghana": "ghana", "mali": "mali", "zambie": "zambia", "zambia": "zambia",
    "keni": "kenya", "kena": "kenya", "jar": "south africa",

    "cesko": "czech", "czechia": "czech", "slovensko": "slovakia", "spanelsko": "spain", "litva": "lithuania",
    "rakousko": "austria", "svedsko": "sweden", "kanada": "canada", "svycarsko": "switzerland",
    "nemecko": "germany", "francie": "france", "italie": "italy", "anglie": "england", "skotsko": "scotland",
    "irsko": "ireland", "polsko": "poland", "madarsko": "hungary", "slovinsko": "slovenia",
    "chorvatsko": "croatia", "srbsko": "serbia", "rumunsko": "romania", "bulharsko": "bulgaria",
    "recko": "greece", "turecko": "turkey", "turkiye": "turkey", "ukrajina": "ukraine", "rusko": "russia",
    "belorusko": "belarus", "lotyssko": "latvia", "estonsko": "estonia", "finsko": "finland",
    "norsko": "norway", "dansko": "denmark", "nizozemsko": "netherlands", "holandsko": "netherlands",
    "belgie": "belgium", "portugalsko": "portugal", "japonsko": "japan", "cina": "china",
    "kazachstan": "kazakhstan", "brazilie": "brazil", "mexiko": "mexico", "australie": "australia",
    "gruzie": "georgia", "armenie": "armenia", "albanie": "albania", "izrael": "israel", "kypr": "cyprus",
    "lucembursko": "luxembourg", "moldavsko": "moldova", "azerbajdzan": "azerbaijan", "maroko": "morocco",
    "tunisko": "tunisia", "alzirsko": "algeria", "nigerie": "nigeria", "kamerun": "cameroon",
    "kolumbie": "colombia", "ekvador": "ecuador", "egypt": "egypt", "slovakia": "slovakia",
}
STOPWORDS |= {"republic", "bk", "nk", "hk", "if", "ik", "zbrojovka"}   # "Czech Republic" = "Česko", "BK Hacken" = "Häcken"
COUNTRY_PHRASES.update({"pobr slonoviny": "ivory coast", "sev macedonsko": "north macedonia", "sev irsko": "northern ireland"})
# 12. 11. z auditu párovania (state.pair_audit): Bet365 v oklieštenom obsahu píše krajiny po anglicky
COUNTRY_PHRASES.update({"svata lucie": "st lucia", "svata lucia": "st lucia", "saint lucia": "st lucia",
                        "stredoafr rep": "central african republic", "stredoafricka republika": "central african republic",
                        "stredoafricka rep": "central african republic"})
# „Dominica“ (Dominika) a „Dominican Republic“ sú dve krajiny – bez vlastného slova si boli podobné na 0,9 a spárovali by sa
COUNTRY_PHRASES.update({"dominikanska rep": "domrep", "dominican republic": "domrep", "dominican rep": "domrep"})
COUNTRIES_CS.update({"portoriko": "puerto rico", "dominika": "dominica", "bermudy": "bermuda", "komory": "comoros", "kongo": "congo"})
_COUNTRY_EN = set(COUNTRIES_CS.values()) | set(COUNTRY_PHRASES.values()) | {"skotsko", "scotland", "ukraine", "germany", "sweden"}
CITY = {"munich": "munchen", "prague": "praha", "vienna": "wien", "cologne": "koln", "turin": "torino",
        "milan": "milano", "rome": "roma", "lisbon": "lisboa", "belgrade": "beograd", "warsaw": "warszawa",
        "bucharest": "bucuresti", "bukurest": "bucuresti", "bukarest": "bucuresti"}


# Kluby, ktoré stávkovky volajú úplne inak (doplniť podľa auditu párovania): názov -> spoločný názov
CLUB_ALIASES = {
    "nac": "breda", "nac breda": "breda", "roda jc": "roda kerkrade", "roda jc kerkrade": "roda kerkrade",
    "young violets wien": "austria wien am", "young violets": "austria wien am",
    "sfk vrchovina": "nove mesto na morave", "vrchovina": "nove mesto na morave",
    "ofk banik lehota": "lehota pod vtacnikom", "banik lehota": "lehota pod vtacnikom",
    "wests apia": "apia leichhardt", "wests apia fc": "apia leichhardt",
    "the new saints": "tns", "psv eindhoven": "psv", "jong psv eindhoven": "jong psv",
    # 8. 11.: rozdiely Bet365 / Tipsport / Pinnacle / Stake (rovnaký čas, iný zápis)
    "nottingham": "nottm forest", "nottingham forest": "nottm forest",
    "manchester city": "man city", "manchester united": "man utd", "manchester utd": "man utd",
    "sheffield united": "sheff utd", "sheffield utd": "sheff utd", "sheffield wednesday": "sheff wed",
    "sheffield wed": "sheff wed", "paris sg": "psg", "paris saint germain": "psg", "paris st germain": "psg",
    "monchengladbach": "gladbach", "borussia monchengladbach": "gladbach", "borussia m gladbach": "gladbach",
    "m gladbach": "gladbach", "bor monchengladbach": "gladbach",
    "bilbao": "athletic club", "athletic bilbao": "athletic club", "ath bilbao": "athletic club",
    "cz beograd": "crvena zvezda", "red star belgrade": "crvena zvezda", "crvena zvezda beograd": "crvena zvezda",
    "los angeles fc": "lafc", "rb new york": "ny red bulls", "new york red bulls": "ny red bulls",
    "new york rb": "ny red bulls", "alkmaar": "az", "az alkmaar": "az", "nijmegen": "nec", "nec nijmegen": "nec",
    "waalwijk": "rkc", "rkc waalwijk": "rkc", "hellerup": "hik", "hik hellerup": "hik",
    "aalborg": "aab", "aalborg bk": "aab", "uc dublin": "ucd", "atletico mg": "atletico mineiro",
    "tigres uanl": "tigres", "vasco da gama": "vasco", "estudiantes lp": "estudiantes de la plata",
    "lucerne": "luzern", "fc luzern": "luzern", "yb bern": "young boys", "yb": "young boys",
    "bsc young boys": "young boys", "young boys bern": "young boys", "fac wien": "floridsdorfer ac",
    "fac": "floridsdorfer ac", "matsumoto y fc": "matsumoto yamaga", "yamaga": "matsumoto yamaga",
    "bw linz": "blau weiss linz", "fc blau weiss linz": "blau weiss linz",
    "pen y bont": "penybont", "pen y bont fc": "penybont", "husa agadir": "hassania agadir",
    "hassania union sport agadir": "hassania agadir", "uts rabat": "union touarga", "ab gladsaxe": "ab",
    "gaziantep fk": "gaziantep", "gazisehir gaziantep": "gaziantep", "gaziantep srl": "gaziantep srl",
    # 9. 11. z diagnostiky near_misses na živých dátach
    "kafr qasem": "kfar kasem", "hap afula": "hapoel afula", "san sebastian b": "real sociedad b",
    "asu poli": "politehnica timisoara", "poli timisoara": "politehnica timisoara",
    "kridla sovietov": "krylia sovetov", "sibirski snajperi": "sibirskie snaipery",
    "torpedo nn": "novgorod", "torpedo nizhny novgorod": "novgorod", "torpedo n novgorod": "novgorod",
    "ak bars kazan": "ak bars", "tec universitario": "tecnico universitario", "tecnico un": "tecnico universitario",
    # 12. 11. z merania pokrytia (near_misses): hokej a volejbal
    "hv71": "hv 71", "zsc lions": "zurich", "zsc": "zurich", "ciudad voley": "ciudad de buenos aires",
    "calvo sotelo": "puertollano", "calvo sotelo puertollano": "puertollano", "olimpo b blanca": "olimpo",
    "club olimpo": "olimpo", "olimpo bahia blanca": "olimpo", "ec kac": "klagenfurt", "kac": "klagenfurt",
    "ec die adler kitzbuhel": "kitzbuhel", "die adler kitzbuhel": "kitzbuhel",
    "kimberley mar del plata": "kimberley", "kimberley de mar del plata": "kimberley",
    # 12. 11. večer z pair_audit / near_misses (Bet365 sám, hoci zápas majú aj ostatní)
    "s a e": "uae", "sae": "uae", "b93 copenhagen": "b 93", "b 93 copenhagen": "b 93", "b93": "b 93",
    # ten istý klub tromi zápismi (Fortuna „Transilvania Acad.“, Bet365 „Transilvania Sport Academy“, Tipos „ACS Academica
    # Transilvania Tg-Mures“); backtest 12. 11.: alias len pre dva z nich rozbil spojenie Fortuna + Tipos
    "transilvania acad": "academica transilvania", "transilvania sport academy": "academica transilvania",
    "acs academica transilvania tg mures": "academica transilvania", "academica transilvania tg mures": "academica transilvania",
    "acs axi arena": "axi adunatii copaceni",
    "axi arena": "axi adunatii copaceni", "electrosid titu": "urban titu",
    "cso teleajenul valeni de munte": "valenii de munte", "teleajenul valeni de munte": "valenii de munte",
    "valeni de munte": "valenii de munte", "acs aro muscelul c lung muscel": "aro muscelul campulung",
    "aro muscelul c lung muscel": "aro muscelul campulung",
    "us st philbert de grandlieu": "saint philbert", "st philbert de grandlieu": "saint philbert",
    "la roche sur yon": "la roche", "jyp jyvaskyla": "jyp", "jyvaskyla": "jyp",
}


def _is_country(name: str) -> bool:
    """Je to názov krajiny (slovensky, česky alebo anglicky)? Podľa slovníkov vyššie."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    plain = " ".join(re.sub(r"[^a-z ]", " ", plain).split())
    return bool(plain) and (plain in COUNTRY_PHRASES or plain in COUNTRIES_CS or plain in _COUNTRY_EN)


def normalize(name: str, v2: bool | None = None) -> str:
    return _normalize(name, _v2(v2))


@lru_cache(maxsize=100_000)
def _normalize(name: str, v2: bool) -> str:
    doubles = "/" in name
    lower_orig = name.lower()
    # 13. 11. 2026: vekové reprezentácie sa nesmú spojiť so seniormi (tip Belgicko U19 – Kazachstan U19 dostal kurzy zo seniorov
    # 17.0 / 41.0). Niké „Belgicko 19“, Tipsport „Belgicko do 19“, Bet365 „Belgium U-19“ = „U19“. Len za názvom krajiny
    # (kluby ako „Hannover 96“ či „Paderborn 07“ ostávajú). Platí v oboch verziách párovania.
    name = re.sub(r"\s*\(\s*(u[\s-]*\d\d)\s*\)$", r" \1", name.strip(), flags=re.I)
    m_age = re.fullmatch(r"(.+?)\s+(?:(?:do|u)[\s-]*)?(1[6-9]|2[0-3])", name.strip(), flags=re.I)
    if m_age and _is_country(m_age.group(1)):
        name = f"{m_age.group(1)} U{m_age.group(2)}"
    else:
        m_y = re.fullmatch(r"(.+?)\s+(?:mlade[zž]|mladez|youth|olympijsk[ýy] t[íi]m)", name.strip(), flags=re.I)
        if m_y and _is_country(m_y.group(1)):
            name = f"{m_y.group(1)} youth"
    name = re.sub(r"\s+Ž$", " women", name.strip())   # Tipsport: "Chemik Police Ž" = ženy
    if v2:
        # Niké: „Everton ž.“ = ženy (malé ž s bodkou). Bez toho sa „Real Madrid“ spojil s „Real Madrid ž.“
        name = re.sub(r"\s+ž\.?$", " women", name, flags=re.I)
        # Bet365: „Everton (Ž)“ = ženy
        name = re.sub(r"\s*\(\s*ž\s*\)", " women", name, flags=re.I)
        # 12. 11. 2026 (meranie pokrytia): Bet365 po slovensky „Boca Juniors rezervný tím“, Niké „Boca Juniors rez.“,
        # Bet365 po anglicky „… Reserves“ – ten istý tím
        name = re.sub(r"\s+(?:rezervn[ýy] t[íi]m|rez\.?)$", " reserves", name, flags=re.I)
        # Niké píše vekové reprezentácie bez „U“: „Island 21“, „Nemecko 19“ = „Island U21“. Len za názvom krajiny
        # (kluby ako „Hannover 96“ či „Paderborn 07“ ostávajú).
        # krajina klubu v zátvorke („Alianza FC (SLV)“ / „Alianza FC(SAL)“) – stávkovky ju píšu rôzne, nič nerozlišuje
        name = re.sub(r"\s*\(\s*[A-Z]{3}\s*\)", "", name)
        name = _BR_STATE.sub(lambda m: " zz" + m.group(1).lower(), name)
    if doubles:                                       # "Melichar-Martinez N." = "Nicole Melichar" (prvé priezvisko)
        name = re.sub(r"(\w)-\w+", r"\1", name)
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"[^a-z0-9 ]", " ", name.lower())
    plain = " ".join(name.split())
    for ph, en in COUNTRY_PHRASES.items():             # "Faerské ostrovy" = "Faroe Islands"
        if ph in plain:
            plain = re.sub(rf"\b{ph}\b", en, plain)
    name = plain
    for alias, canon in CLUB_ALIASES.items():          # celý názov alebo názov + marker (ženy, B…)
        if plain == alias or plain.startswith(alias + " "):
            name = canon + plain[len(alias):]
            break
    # "Koege" = "Köge" (ö -> o) = "Koge": zjednotiť prepis prehlások
    stop = STOPWORDS | V2_STOP if v2 else STOPWORDS
    tokens = [re.sub(r"([aou])e", r"\1", t) if len(t) > 3 else t for t in name.split() if t not in stop]
    tokens = [CITY.get(t, COUNTRIES_CS.get(t, t)) for t in tokens]
    if v2:
        tokens = [V2_CITY.get(t, t) for t in tokens]
    # "(W)" = "Women" = "Ž" – rovnaké slovo pre porovnanie; ale "W." je iniciála ("S.W.Hsieh"), nie ženy
    initial_w = re.search(r"(^|[^a-z])w\.", lower_orig) is not None
    same = {**_SAME, **V2_SAME} if v2 else _SAME
    tokens = [t if (t == "w" and initial_w) else same.get(t, t) for t in tokens]
    # prepis z azbuky/češtiny: "Pjunik Jerevan" = "Pyunik Yerevan", "Chabarovsk" = "Khabarovsk"
    tokens = [t.replace("j", "y").replace("kh", "ch") for t in tokens]
    if doubles:                                     # štvorhra: "A.S.Sanchez/Zaytseva" = "Sanchez/Zaytseva"
        tokens = [t for t in tokens if len(t) > 1] or tokens
    return " ".join(sorted(tokens))


def _initials_match(short: list[str], full: list[str]) -> bool:
    """'fils a' vs 'arthur fils': priezviská sa zhodujú a iniciály sedia na krstné mená."""
    longs = [t for t in short if len(t) > 1]
    inits = [t for t in short if len(t) == 1]
    if not longs or not inits or not set(longs) <= set(full):
        return False
    rest = [t for t in full if t not in longs]
    # viac iniciál ako krstných mien ("Friend J.D.H." = "Jay Friend"): stačí, keď sedia na všetky krstné mená
    if len(inits) > len(rest) >= 1:
        return all(any(r.startswith(i) for i in inits) for r in rest)
    return all(any(r.startswith(i) for r in rest) for i in inits)


def _contained(short: list[str], full: list[str], v2: bool = False) -> bool:
    """'leeds' v 'leeds united', 'hamburg' v 'hamburger' – každé slovo kratšieho názvu
    je začiatkom niektorého slova dlhšieho (min. 4 znaky)."""
    if not short or len(short) > len(full):
        return False
    if max(len(t) for t in short) < 4:
        # v2: krátke názvy („AIK“, „Ski“, „UTE“) len keď je každé slovo celé aj v dlhšom názve – „AIK“ = „AIK Stockholm“
        return v2 and min(len(t) for t in short) >= 3 and all(t in full for t in short)
    return all(any(f.startswith(t) or (len(f) >= 4 and t.startswith(f)) for f in full) for t in short)


def similarity(a: str, b: str, v2: bool | None = None) -> float:
    return _similarity(a, b, _v2(v2))


def orientation(home: str, away: str, ev_home: str, ev_away: str) -> str | None:
    """Poradie strán zápasu zo stávkovky (home, away) voči zlúčenému zápasu: 'same', 'swapped' alebo None (nejasné).
    12. 11. 2026: Rakúsko Ž – Japonsko Ž (Tipsport) vs. Japonsko – Rakúsko (Fortuna). Stará podobnosť dávala všade 0
    (marker Ž len na jednej strane) -> „nie je prehodené“ -> kurz Rakúska zapísaný ako kurz Japonska, falošný 36 % tip.
    Preto v2 s mäkkými ženami a pri nejasnom výsledku None (volajúci kurz nepoužije)."""
    st = _similarity(home, ev_home, True, True) + _similarity(away, ev_away, True, True)
    rv = _similarity(home, ev_away, True, True) + _similarity(away, ev_home, True, True)
    if max(st, rv) < 1.2 or abs(st - rv) < 0.4:
        return None
    return "swapped" if rv > st else "same"


def _is_state(t: str) -> bool:
    return len(t) == 4 and t.startswith("zz")


@lru_cache(maxsize=1_000_000)
def _similarity(a: str, b: str, v2: bool, soft: bool = False) -> float:
    na, nb = _normalize(a, v2), _normalize(b, v2)
    if not na or not nb:
        return 0.0
    if not v2:
        return _sim_core(na, nb, v2)
    ta, tb = na.split(), nb.split()
    if soft:
        # v2 „mäkké ženy“: Fortuna/DOXX ženské zápasy často neoznačia („Juventus – Olympique Lyon“ = „Juventus ž. – Ol. Lyon ž.“).
        # Keď ženy má len jedna strana a druhá nemá žiadne označenie pohlavia, slovo „women“ sa vynechá. Volá sa len pri rovnakom čase.
        wa, wb = "women" in ta, "women" in tb
        if wa != wb:
            ta, tb = [t for t in ta if t != "women"], [t for t in tb if t != "women"]
    best = _sim_core(" ".join(ta), " ".join(tb), v2) if ta and tb else 0.0
    if any(_is_state(t) for t in ta + tb):     # aj bez značky štátu („Nautico PE“ = „Nautico Capibaribe“)
        xa, xb = [t for t in ta if not _is_state(t)], [t for t in tb if not _is_state(t)]
        if xa and xb:
            best = max(best, _sim_core(" ".join(xa), " ".join(xb), v2))
    return best


def _sim_core(na: str, nb: str, v2: bool) -> float:
    if na == nb:
        return 1.0
    ta, tb = na.split(), nb.split()
    if _initials_match(ta, tb) or _initials_match(tb, ta):    # 'Haddad Maia B' = 'Beatriz Haddad Maia'
        return 0.97
    if _markers(ta, v2) != _markers(tb, v2):     # 'Sparta Praha' vs 'Sparta Praha B'
        return 0.0
    if _contained(ta, tb, v2) or _contained(tb, ta, v2):
        return 0.9
    for x, y in ((ta, tb), (tb, ta)):               # 'RW Essen' = 'Rot-Weiss Essen'
        ex = _expand_abbr(x, y)
        if ex != x and (sorted(ex) == sorted(y) or _contained(ex, y, v2)):
            return 0.9
    return SequenceMatcher(None, na, nb).ratio()


def _expand_abbr(short: list[str], full: list[str]) -> list[str]:
    """Skratku (2–3 písmená, ktorá v druhom názve nie je) nahradí slovami druhého názvu, ktorých
    začiatočné písmená ju tvoria: 'rw' + ['essen', 'rot', 'weiss'] -> ['rot', 'weiss']."""
    out, used = [], set(short)
    for t in short:
        if 2 <= len(t) <= 3 and t.isalpha() and t not in full:
            pick = []
            for ch in t:
                w = next((f for f in full if f[0] == ch and f not in used and f not in pick), None)
                if w is None:
                    pick = None
                    break
                pick.append(w)
            if pick:
                out += pick
                used.update(pick)
                continue
        out.append(t)
    return out


def _copy(ev: Event) -> Event:
    """Kópia so samostatnými zoznamami kurzov – zdroje si dáta cachujú, nesmú sa meniť."""
    return replace(ev, markets={m: {o: list(q) for o, q in out.items()} for m, out in ev.markets.items()})


def _swap_sides(ev: Event) -> None:
    """Prehodí domácich a hostí vrátane kurzov (pre prípad, že zdroj ich má naopak)."""
    ev.home, ev.away = ev.away, ev.home
    new = {}
    for key, out in ev.markets.items():
        if "home" in out or "away" in out:
            out = {**out, "home": out.get("away", []), "away": out.get("home", [])}
        if "1X" in out or "X2" in out:
            out = {**out, "1X": out.get("X2", []), "X2": out.get("1X", [])}
        new[swapped_key(key)] = out
    ev.markets = new


# Tenis: Tipsport má odhadovaný čas podľa poradia na kurte (často ±30–60 min od ostatných);
# futbal: občas posun o hodinu (časové pásmo u jedného zdroja). Pri väčšom rozdiele musia obe mená sedieť.
# 8. 11.: Bet365 má pri tenise často začiatok celého programu dňa (13:00), Tipsport odhad (18:00) – až 5 h rozdiel.
# 12. 11. večer: Bet365 má pri priateľských zápasoch a nižších ligách začiatok o 2–2,5 h iný než slovenské stávkovky
# („Kuwait – Syria“ 15:00 vs 17:30, rumunská 3. liga 15:00 vs 13:00). Futbal preto do 3 h, ale nad FAR_TIME len keď
# OBE mená sedia takmer presne – tím nehrá dva zápasy za deň.
LOOSE_TIME = {"tennis": timedelta(hours=8), "soccer": timedelta(hours=3), "icehockey": timedelta(minutes=65),
              "volleyball": timedelta(hours=2), "esports": timedelta(minutes=90)}
FAR_TIME = timedelta(minutes=65)


WIDE_SCAN = {"tennis"}          # športy s málo zápasmi – kandidáti z celého okna LOOSE_TIME (nielen ±1 interval)
# v2: aj ostatné športy – „Sutjeska – Leotar“ mal na Bet365 čas o 30 min iný a do porovnania sa vôbec nedostal
V2_WIDE_SCAN = {"tennis", "soccer", "icehockey", "volleyball"}


def same_event(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool | None = None) -> str | None:
    """Vráti 'same', 'swapped' alebo None."""
    v2 = _v2(v2)
    if a.sport != b.sport or a.live != b.live:
        return None
    diff = abs(a.start - b.start) if not a.live else timedelta(0)
    if diff > LOOSE_TIME.get(a.sport, time_tol):
        return None
    # Virtuálny futbal (FIFA/eFootball: „Real Madrid (pimchik)“): tí istí hráči hrajú každých ~10 min, raz doma, raz vonku,
    # a „Real Madrid (GHOST)“ je iný hráč. 9. 11. backtest: zlievanie rôznych zápasov = falošné 8–21 % surebety.
    # Preto virtuálny futbal (hráč v zátvorke aspoň na jednej strane): čas do 3 min a hráč musí sedieť.
    # Bežný esport (CS2, Dota – bez zátvoriek) ostáva po starom: stávkovky tam majú bežne rôzne časy začiatku.
    if a.sport == "esports" and not a.live and (_has_tags(a) or _has_tags(b)):
        if diff > timedelta(minutes=3):
            return None
        if not _tags_ok(a, b):
            return None
    loose = diff > time_tol            # čas nesedí presne -> mená musia sedieť takmer presne
    rel = _same_names(a, b, threshold, diff, loose, v2, False)
    if rel is None and v2 and not a.live and diff <= timedelta(minutes=5):
        rel = _same_names(a, b, threshold, diff, loose, v2, True)   # „mäkké ženy“ len pri rovnakom čase
    return rel


def _same_names(a: Event, b: Event, threshold: float, diff: timedelta, loose: bool, v2: bool, soft: bool) -> str | None:
    for rel, (h, w) in (("same", (b.home, b.away)), ("swapped", (b.away, b.home))):
        s1, s2 = _similarity(a.home, h, v2, soft), _similarity(a.away, w, v2, soft)
        if loose:
            # tenis: hráč nehrá dvakrát za deň s tým istým súperom -> stačí 0.9 ("Coleman Wong" = "Wong Chak Lam Coleman")
            need = 0.9 if a.sport == "tennis" else 0.95
            if s1 >= need and s2 >= need:
                return rel
            # v2: jeden tím rovnaký, druhý len doplnený („Leotar“ = „Leotar Trebinje“, „Bourges Foot“ = „Bourges Foot 18“);
            # tím nehrá dva zápasy v rozpätí LOOSE_TIME. Markery (ženy, B, U19) sú už overené v similarity.
            if v2 and max(s1, s2) >= 0.95 and min(s1, s2) >= 0.9 and not (a.sport == "soccer" and diff > FAR_TIME):
                return rel
            continue
        # obe mená sedia, alebo jedno sedí takmer presne a druhé aspoň čiastočne
        # (napr. 'Bayern Munich' vs 'Bayern München') – v rovnakom čase a športe
        # rovnaký čas (do 5 min): jeden tím takmer isto ten istý a druhý aspoň čiastočne – tím nehrá dva zápasy naraz
        # ('Sporting - Man Utd' = 'Sporting Lisboa - Manchester United', 'Arbroath - Ayr' = 'Arbroath - Ayr United')
        exact = not a.live and diff <= timedelta(minutes=5)
        strong = a.home if s1 >= s2 else a.away
        if (s1 >= threshold and s2 >= threshold) or (max(s1, s2) >= 0.95 and min(s1, s2) >= 0.5) \
                or (exact and max(s1, s2) >= 0.9 and min(s1, s2) >= 0.55) \
                or (exact and max(s1, s2) >= 0.95 and min(s1, s2) >= 0.35 and len(_normalize(strong, v2)) >= 6):
            if a.live and a.score and b.score:
                sb = b.score if rel == "same" else "-".join(reversed(b.score.split("-")))
                if sb != a.score:
                    return "score_mismatch"
            return rel
    return None


_TAG = re.compile(r"\(([^)]+)\)")


def _tags(name: str) -> str | None:
    m = _TAG.search(name or "")
    return re.sub(r"[^a-z0-9]", "", m.group(1).lower()) if m else None


def _has_tags(e: Event) -> bool:
    return bool(_tags(e.home) or _tags(e.away))


def _tags_ok(a: Event, b: Event) -> bool:
    """Hráčske prezývky v zátvorkách (virtuálny futbal) musia sedieť – v tom istom alebo prehodenom poradí."""
    ta, tb = (_tags(a.home), _tags(a.away)), (_tags(b.home), _tags(b.away))
    if not any(ta) and not any(tb):
        return True                      # bez prezývok (CS2, Dota…) – bežné párovanie
    if not any(ta) or not any(tb):
        return False                     # hráčsky zápas vs. virtuálna liga bez hráčov (eSim) – iný zápas
    return ta == tb or ta == tb[::-1]


@lru_cache(maxsize=100_000)
def _prefixes(home: str, away: str, v2: bool = False) -> frozenset:
    """Začiatky slov (4 znaky) oboch mien – rýchly predvýber: zápasy bez jediného spoločného začiatku
    slova nemôžu byť ten istý zápas (aliasy a preklady rieši normalize)."""
    return frozenset(t[:4] for t in (_normalize(home, v2) + " " + _normalize(away, v2)).split())


def _bucket(ev: Event, size: int) -> int:
    return int(ev.start.timestamp() // size)


def merge_sources(
    sources: list[list[Event]],
    threshold: float = 0.8,
    time_tol: timedelta = timedelta(minutes=15),
    v2: bool | None = None,
) -> list[Event]:
    """Zlúči zápasy z viacerých zdrojov do jedného zoznamu.

    Kandidáti sa hľadajú len v rovnakom športe a (prematch) v blízkom čase – index namiesto
    porovnávania každého s každým, takže aj tisíce zápasov sa spárujú za zlomok sekundy."""
    v2 = _v2(v2)
    wide = V2_WIDE_SCAN if v2 else WIDE_SCAN
    size = max(60, int(time_tol.total_seconds()))
    merged: list[Event] = []
    used: dict[int, set[int]] = {}        # id(zlúčený zápas) -> z ktorých zdrojov už má zápas
    order: dict[int, int] = {}            # id(zlúčený zápas) -> poradie (prvý nájdený vyhráva)
    index: dict[tuple, list[Event]] = {}
    names: dict[tuple, list[Event]] = {}  # (šport, meno domácich, meno hostí) – pre zápasy s iným časom
    for si, events in enumerate(sources):
        for ev in events:
            if ev.live:
                cands = index.get((ev.sport, True, 0), [])
            else:
                # 1) bežné okno ±1 interval (rýchle); 2) až keď nič, zápasy s ROVNAKÝMI menami (po normalizácii)
                #    v širšom okne LOOSE_TIME – cez slovník mien, nie porovnávaním všetkého so všetkým
                b = _bucket(ev, size)
                cands = [m for d in (-1, 0, 1) for m in index.get((ev.sport, False, b + d), [])]
                cands.sort(key=lambda m: order[id(m)])
                nh, na = _normalize(ev.home, v2), _normalize(ev.away, v2)
                cands += [m for m in names.get((ev.sport, nh, na), []) + names.get((ev.sport, na, nh), [])
                          if m not in cands]
                if ev.sport in wide:           # tenis (v2 aj ďalšie): iné časy pri rovnakých (nie úplne rovnako písaných) menách
                    k = int(LOOSE_TIME[ev.sport].total_seconds() // size) + 1
                    seen = set(map(id, cands))
                    cands += [m for d in range(-k, k + 1) if abs(d) > 1
                              for m in index.get((ev.sport, False, b + d), []) if id(m) not in seen]
            target = None
            pre = _prefixes(ev.home, ev.away, v2)
            for m in cands:
                if si in used[id(m)]:      # dva zápasy z jedného zdroja nie sú ten istý zápas
                    continue
                if not ev.live and pre.isdisjoint(_prefixes(m.home, m.away, v2)):
                    continue
                rel = same_event(m, ev, threshold, time_tol, v2)
                if rel == "score_mismatch":
                    # rovnaký zápas, ale iné skóre = jedna stávkovka má staré dáta -> nespájať
                    target = "skip"
                    break
                if rel:
                    if rel == "swapped":
                        ev = _copy(ev)
                        _swap_sides(ev)
                    target = m
                    break
            if target == "skip":
                continue
            if target is None:
                ev = _copy(ev)
                merged.append(ev)
                used[id(ev)] = {si}
                order[id(ev)] = len(merged)
                key = (ev.sport, True, 0) if ev.live else (ev.sport, False, _bucket(ev, size))
                index.setdefault(key, []).append(ev)
                if not ev.live:
                    names.setdefault((ev.sport, _normalize(ev.home, v2), _normalize(ev.away, v2)), []).append(ev)
                continue
            used[id(target)].add(si)
            for market, outcomes in ev.markets.items():
                for outcome, quotes in outcomes.items():
                    for q in quotes:
                        target.add_quote(market, outcome, q)
    return merged


def resolve(
    sources: list[list[Event]],
    threshold: float = 0.8,
    time_tol: timedelta = timedelta(minutes=15),
    v2: bool | None = None,
) -> Resolution:
    """Párovanie s tromi výsledkami (D1/D2): potvrdené zápasy, neisté hypotézy, rozhodnutia o pároch."""
    return Resolution(confirmed=merge_sources(sources, threshold, time_tol, v2))

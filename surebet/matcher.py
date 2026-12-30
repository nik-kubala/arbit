"""Párovanie zápasov medzi rôznymi zdrojmi dát.

Rôzne stávkovky píšu mená rôzne: "Sardo, Gabriel" vs "Gabriel Sardo",
"Boston Celtics" vs "Celtics Boston", diakritika, skratky... Táto časť
je v reálnom scanneri najviac práce. Tu je rozumný základ:
  - normalizácia (malé písmená, bez diakritiky, bez interpunkcie)
  - porovnanie zoradených slov (poradie slov nevadí)
  - zhoda času začiatku (tolerancia)
  - detekcia prehodených domácich/hostí

Fáza 1 (WP1.1–1.4, 1.7): resolve() vracia potvrdené skupiny, neisté hypotézy
(ProvisionalGroup, dôvody ambiguous_orientation / ambiguous_event) a rozhodnutia
o pároch. Orientácia sa vyhodnocuje v oboch poradiach; bez marže ORIENT_MARGIN je
orientácia neistá a pár ide do provizórnej skupiny len s trhmi bez strán.
Súťažná trieda (ženy / U19 / B tím) z mena AJ súťaže je veto. Dvojica = dvaja ľudia,
obaja musia sedieť. LIVE: časové okno len pri skutočných začiatkoch (start_real),
kontrola prezývok hráčov, normalizácia skóre; nesúlad skóre nespája, ale zápas
nezahodí. Potvrdené skupiny nesú members a canonical_id.
"""
from __future__ import annotations

import copy
import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import chain, combinations

from . import identity as _identity
from .markets import side_free, swapped_key, swapped_outcome
from .models import Event, ProvisionalGroup, Resolution, SnapshotMarkets, canonical_event_id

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
    # kurátorské zlaté páry (test_matcher_near T) – stávkovky píšu klub úplne inak (WP2.C kalibrácia):
    "omag consolini san giovanni women": "marignano women",   # Omag Consolini San Giovanni = Marignano (ženský volejbal, T-pár)
    "cefat": "atletas do tirol", "cefat ce": "atletas do tirol",  # CEFAT = CF Atletas do Tirol (futsal)
}

# ---------------------------------------------------------------------------
# Wave 1 (P1/P5/P6): Viacjazyčná kanonikalizácia, transliterácia, RIVAL/CITY/ctx vetá
# a športovo adaptívne časové okná (zdieľané medzi matcher.resolve_verified a inspector/confidence.py).
# ---------------------------------------------------------------------------

_W1_PHRASES: dict[str, str] = {
    "faerske ostrovy": "faroe islands", "cerna hora": "montenegro", "cierna hora": "montenegro",
    "severni irsko": "northern ireland", "severne irsko": "northern ireland", "sev irsko": "northern ireland",
    "bosna a hercegovina": "bosnia", "bosnia and herzegovina": "bosnia", "bosnia herzegovina": "bosnia",
    "severni makedonie": "north macedonia", "severne macedonsko": "north macedonia",
    "sev macedonsko": "north macedonia", "nordmazedonien": "north macedonia",
    "san marino": "sanmarino", "novy zeland": "new zealand", "jizni korea": "south korea",
    "juzna korea": "south korea", "korea republic": "south korea", "republic of korea": "south korea",
    "spojene arabske emiraty": "uae", "united arab emirates": "uae",
    "saudska arabie": "saudi arabia", "saudska arabia": "saudi arabia",
    "spojene staty": "usa", "united states": "usa", "jizni afrika": "south africa", "juzna afrika": "south africa",
    "pobrezi slonoviny": "ivory coast", "pobrezie slonoviny": "ivory coast",
    "pobr slonoviny": "ivory coast", "cote d ivoire": "ivory coast",
    "kapverdy": "cape verde", "cabo verde": "cape verde", "trinidad a tobago": "trinidad and tobago",
    "dominikanska republika": "domrep", "dominikanska rep": "domrep",
    "dominican republic": "domrep", "dominican rep": "domrep",
    "svata lucie": "st lucia", "svata lucia": "st lucia", "saint lucia": "st lucia",
    "stredoafricka republika": "central african republic", "stredoafr rep": "central african republic",
    "czech republic": "czech", "severna korea": "north korea",
    "v britania": "great britain", "velka britania": "great britain", "velka britanie": "great britain",
    "n zeland": "new zealand", "s arabia": "saudi arabia", "j korea": "south korea",
    "st petersburg": "st petersburg", "sankt peterburg": "st petersburg", "petrohrad": "st petersburg",
    # Klubové skratky
    "man city": "manchester city", "man united": "manchester united", "man utd": "manchester united",
    "sporting l": "sporting lisboa", "un berlin": "union berlin", "univ cluj": "universitatea cluj",
    "part beograd": "partizan beograd", "v sarsfield": "velez sarsfield", "santa fe": "santafe",
    "paris sg": "paris saint germain", "psg": "paris saint germain",
    "hap haifa": "hapoel haifa", "hap tel aviv": "hapoel tel aviv", "hap beer sheva": "hapoel beer sheva",
    "mac haifa": "maccabi haifa", "mac tel aviv": "maccabi tel aviv",
}

_W1_WORDS: dict[str, str] = {
    "island": "iceland", "lotysko": "latvia", "lotyssko": "latvia", "rakusko": "austria", "rakousko": "austria",
    "svajciarsko": "switzerland", "svycarsko": "switzerland", "francuzsko": "france", "francie": "france",
    "taliansko": "italy", "italie": "italy", "anglicko": "england", "anglie": "england",
    "grecko": "greece", "recko": "greece", "bielorusko": "belarus", "belorusko": "belarus",
    "belgicko": "belgium", "belgie": "belgium", "brazilia": "brazil", "brazilie": "brazil",
    "australie": "australia", "australsko": "australia", "gruzinsko": "georgia", "gruzie": "georgia",
    "armensko": "armenia", "armenie": "armenia", "albansko": "albania", "albanie": "albania",
    "luxembursko": "luxembourg", "lucembursko": "luxembourg", "makedonie": "north macedonia",
    "macedonsko": "north macedonia", "lichtenstejnsko": "liechtenstein", "lichtenstajnsko": "liechtenstein",
    "argentinie": "argentina", "argentina": "argentina", "bolivie": "bolivia", "kostarika": "costa rica",
    "jamajka": "jamaica", "salvador": "el salvador", "katar": "qatar", "irak": "iraq",
    "jordansko": "jordan", "libanon": "lebanon", "syrie": "syria", "kuvajt": "kuwait",
    "indie": "india", "indonesie": "indonesia", "indonezia": "indonesia", "thajsko": "thailand",
    "malajsie": "malaysia", "malajzia": "malaysia", "filipiny": "philippines", "zambie": "zambia",
    "keni": "kenya", "kena": "kenya", "jar": "south africa", "cesko": "czech", "czechia": "czech",
    "slovensko": "slovakia", "spanelsko": "spain", "spanielsko": "spain", "litva": "lithuania",
    "svedsko": "sweden", "kanada": "canada", "nemecko": "germany", "skotsko": "scotland",
    "irsko": "ireland", "polsko": "poland", "madarsko": "hungary", "slovinsko": "slovenia",
    "chorvatsko": "croatia", "srbsko": "serbia", "rumunsko": "romania", "bulharsko": "bulgaria",
    "turecko": "turkey", "turkiye": "turkey", "ukrajina": "ukraine", "rusko": "russia",
    "estonsko": "estonia", "finsko": "finland", "norsko": "norway", "dansko": "denmark",
    "nizozemsko": "netherlands", "holandsko": "netherlands", "portugalsko": "portugal",
    "japonsko": "japan", "cina": "china", "kazachstan": "kazakhstan", "mexiko": "mexico",
    "izrael": "israel", "kypr": "cyprus", "moldavsko": "moldova", "azerbajdzan": "azerbaijan",
    "maroko": "morocco", "tunisko": "tunisia", "alzirsko": "algeria", "nigerie": "nigeria",
    "kamerun": "cameroon", "kolumbie": "colombia", "kolumbia": "colombia", "ekvador": "ecuador",
    "portoriko": "puerto rico", "dominika": "dominica", "bermudy": "bermuda", "komory": "comoros",
    "kongo": "congo", "uruguaj": "uruguay", "paraguaj": "paraguay", "cile": "chile",
    "tchajwan": "taiwan", "singapur": "singapore", "bahrajn": "bahrain", "brasil": "brazil",
    # DE (Bet365)
    "armenien": "armenia", "zypern": "cyprus", "schottland": "scotland", "deutschland": "germany",
    "osterreich": "austria", "oesterreich": "austria", "schweiz": "switzerland", "frankreich": "france",
    "italien": "italy", "spanien": "spain", "niederlande": "netherlands", "belgien": "belgium",
    "tschechien": "czech", "slowakei": "slovakia", "polen": "poland", "ungarn": "hungary",
    "kroatien": "croatia", "serbien": "serbia", "rumanien": "romania", "bulgarien": "bulgaria",
    "griechenland": "greece", "turkei": "turkey", "russland": "russia", "schweden": "sweden",
    "norwegen": "norway", "danemark": "denmark", "finnland": "finland", "irland": "ireland",
    "nordirland": "northern ireland", "albanien": "albania", "georgien": "georgia", "moldawien": "moldova",
    "kasachstan": "kazakhstan", "litauen": "lithuania", "lettland": "latvia", "estland": "estonia",
    "slowenien": "slovenia", "luxemburg": "luxembourg", "weissrussland": "belarus",
    "aserbaidschan": "azerbaijan", "nordmazedonien": "north macedonia",
    # Mestá (EN/SK/CS/DE)
    "munich": "munchen", "mnichov": "munchen", "prague": "praha", "vienna": "wien", "vieden": "wien",
    "cologne": "koln", "kolner": "koln", "turin": "torino", "milan": "milano", "rome": "roma", "rim": "roma",
    "drazdany": "dresden", "lipsko": "leipzig", "neapol": "napoli", "janov": "genoa", "antverpy": "antwerp",
    "bremy": "bremen", "stetin": "szczecin", "zahreb": "zagreb", "kodan": "copenhagen", "kobenhavn": "copenhagen",
    "lubljana": "ljubljana", "lublana": "ljubljana", "solun": "thessaloniki",
    "kyjiv": "kyiv", "kiev": "kyiv", "kijev": "kyiv", "kyjev": "kyiv",
    "kluz": "cluj", "charkov": "kharkiv", "ateny": "athens", "belehrad": "beograd", "belgrade": "beograd",
    "lisabon": "lisboa", "lisbon": "lisboa", "varsava": "warszawa", "warsaw": "warszawa",
    "bucharest": "bucuresti", "bukurest": "bucuresti", "bukarest": "bucuresti",
    "moskva": "moscow", "pireus": "piraeus", "naser": "nasr", "nasser": "nasr",
    # Skratky klubových predpôn (zachráni Hap.Haifa bez oslabenia ctx)
    "hap": "hapoel", "mac": "maccabi", "utd": "united", "atl": "atletico",
}

_W1_COUNTRIES = frozenset(_W1_WORDS.values()) | frozenset(_W1_PHRASES.values())
_W1_PHRASE_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(_W1_PHRASES, key=len, reverse=True)) + r")\b"
)
_W1_SPECIAL_TRANS = str.maketrans({
    "ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "đ": "d", "Đ": "d",
    "ł": "l", "Ł": "l", "œ": "oe", "Œ": "oe", "þ": "th", "Þ": "th", "ß": "ss",
})
_W1_STOP = frozenset({
    "fc", "sc", "sk", "sv", "ac", "fk", "cf", "cd", "afc", "bk", "hc", "hk", "tsg", "vfb", "vfl", "rb",
    "as", "us", "ss", "ud", "club", "de", "the", "if", "ik", "nk", "mfk", "ofk", "tj", "ks", "kv", "jk",
    "cs", "ca", "cr", "se", "ec", "sd", "fsv", "spvgg", "ssc", "calcio", "v", "vs", "sa", "spor", "kk",
    "gnk", "hnk", "kfc", "bc", "sk", "msk", "mhk", "jhc", "mhc", "cfc", "rc", "rcd", "sl",
})
_W1_GENERIC = frozenset({
    "al", "el", "la", "le", "los", "town", "city", "united", "utd", "county", "rovers", "athletic",
    "atletico", "sporting", "real", "deportivo", "inter", "dynamo", "dinamo", "olympic", "olympique",
    "ol", "st", "saint", "san", "santa", "sport", "sports", "fk", "team", "esports", "gaming",
    "academy", "junior", "juniors", "hapoel", "hap", "maccabi", "mac", "beitar", "bnei", "ironi",
    "sk", "spor", "clube", "esporte", "nacional", "union", "racing", "gimnasia", "independiente",
    "sparta", "slavia", "banik", "dukla", "slovan", "tatran", "lokomotiv", "spartak", "cska",
})
_W1_CITY = frozenset({
    "zagreb", "praha", "prague", "praga", "bratislava", "kosice", "budapest", "wien", "vienna",
    "beograd", "belgrade", "warszawa", "warsaw", "krakow", "cracow", "ljubljana", "sofia",
    "bucuresti", "bucharest", "moskva", "moscow", "kyiv", "kiev", "istanbul", "madrid", "lisboa",
    "lisbon", "roma", "rome", "milano", "milan", "london", "paris", "berlin", "munchen", "munich",
    "plzen", "brno", "ostrava", "zilina", "nitra", "trnava", "athens", "athina", "sarajevo",
    "skopje", "tirana", "podgorica", "riga", "vilnius", "tallinn", "minsk", "amsterdam", "brussels",
    "barcelona", "split", "rijeka", "osijek", "torino", "genoa", "verona",
})
_W1_RIVAL = frozenset({
    "city", "united", "inter", "milano", "real", "athletic", "atletico", "rovers", "county",
    "town", "sporting", "dynamo", "olympic", "olympique", "wednesday", "wanderers", "albion",
    "hotspur", "forest", "palace", "villa", "sociedad", "rayo", "espanyol", "germain", "paris",
    "lokomotiv", "spartak", "cska", "torpedo", "slavia", "sparta", "hapoel", "maccabi", "beitar",
})
_W1_MARKER_WORD = re.compile(
    r"^(?:u\d{2}s?|ii|iii|res|rez|reserves?|rezervy|women|zeny|ladies|wfc|jong|castilla|atletic|"
    r"amateure|youth|juniors?|academy|youngsters|damen|frauen|feminino|femenino|femeni|femminile|"
    r"femenil|kobiet|dames|kvinner|naiset|nxt|ares|talent|rising|fe|female|fem|b|c)$"
)
_W1_SURNAME_COMMA_RE = re.compile(
    r"^\s*([^\W\d_][^\W\d_]*(?:[-'’][^\W\d_]+)*)\s*,\s*([^\W\d_][^\W\d_.'’-]+)\s*$", re.U
)
_W1_CC_GROUPS = {
    "sa": ("ksa", "saud", "sau"), "ae": ("uae", "sae", "are"), "kw": ("kuv", "kuw", "kw"),
    "qa": ("qat", "kat"), "om": ("oma", "omn"), "bh": ("bhr", "bah"), "eg": ("egy",),
    "iq": ("irq",), "sy": ("syr",), "jo": ("jor",), "ar": ("arg",), "sd": ("sdn", "sud"),
    "hn": ("hnd", "hon"), "sv": ("slv",),
}
_W1_CC = {code: canon for canon, codes in _W1_CC_GROUPS.items() for code in (canon, *codes)}
_W1_PLAYER_TAG_RE = re.compile(r"\(([^()]+)\)\s*$")
_W1_TAG_IGNORE_RE = re.compile(r"^(?:w|z|ž|f|women|zeny|ladies|wfc|u\s*\d{2}|ii|res|reserves?|b|am\.?)$", re.I)


@lru_cache(maxsize=65_536)
def pre_raw_name(name: str) -> str:
    """Predspracovanie surového mena pred zložením diakritiky (port z names.js preRaw bez bugu holého Z)."""
    parts = []
    for p in str(name or "").split("/"):
        m = _W1_SURNAME_COMMA_RE.match(p)
        parts.append(f"{m.group(1)} {m.group(2)[0].upper()}." if m else p)
    n = "/".join(parts)
    n = re.sub(r"\s+ž\.?$", " women", n, flags=re.I)
    n = re.sub(r"\s+(?:rezervn[ýy]\s+t[íi]m|rez\.?)$", " reserves", n, flags=re.I)
    n = re.sub(r"\s+jun\.?$", " U20", n, flags=re.I)
    n = re.sub(r"\s*\(\s*(?:[A-Z]{3}|SAUD|KW|SA|AE|QA|OM|BH|EG|IQ|SY|JO|SD|HN|SV)\s*\)", "", n)
    m = re.match(r"^(.+\D)\s+(1[7-9]|2[0-3])$", n.strip())
    if m:
        n = f"{m.group(1)} U{m.group(2)}"
    return n


@lru_cache(maxsize=65_536)
def canon_name(name: str) -> str:
    """Viacjazyčná kanonikalizácia mena (SK/CS/EN/DE krajiny, mestá, kluby, ne-NFD písmená ø/æ/đ/ł/œ/þ/ß)."""
    raw = pre_raw_name(name).translate(_W1_SPECIAL_TRANS)
    folded = unicodedata.normalize("NFKD", raw)
    folded = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    folded = re.sub(r"\(\s*(?:w|z|zeny|women)\s*\)", " women ", folded)
    folded = re.sub(r"[^a-z0-9]+", " ", folded).strip()
    if not folded:
        return ""
    n = _W1_PHRASE_RE.sub(lambda m: _W1_PHRASES[m.group(1)], f" {folded} ").strip()
    words = [_W1_WORDS.get(w, w) for w in n.split()]
    n = " ".join(words)
    m = re.match(r"^(.+?)\s+(1[7-9]|2[0-3])$", n)
    if m and m.group(1) in _W1_COUNTRIES:
        n = f"{m.group(1)} u{m.group(2)}"
    return n


def _tr0(w: str) -> str:
    return (w.replace("zh", "z").replace("kh", "h").replace("ch", "c").replace("sh", "s")
            .replace("ts", "c").replace("ph", "f").replace("th", "t")
            .replace("y", "i").replace("j", "i").replace("w", "v").replace("c", "k"))


@lru_cache(maxsize=65_536)
def tr_fold(w: str) -> str:
    return _tr0(w)


@lru_cache(maxsize=65_536)
def tr1_fold(w: str) -> str:
    return _tr0(w.replace("kh", "k"))


def lev1(x: str, y: str) -> bool:
    """Presne 1 úprava (zámena alebo vloženie) pri |len(x)-len(y)| <= 1 a rovnakom prvom aj poslednom znaku."""
    if len(x) > len(y):
        x, y = y, x
    if len(y) - len(x) > 1:
        return False
    i = 0
    while i < len(x) and x[i] == y[i]:
        i += 1
    if len(x) == len(y):
        return x[i + 1:] == y[i + 1:]
    return x[i:] == y[i + 1:]


def exact_tok(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) >= 5 and len(b) >= 5 and (tr_fold(a) == tr_fold(b) or tr1_fold(a) == tr1_fold(b)):
        return True
    x, y = (a, b) if len(a) <= len(b) else (b, a)
    if len(x) >= 6 and y.startswith(x) and re.fullmatch(r"r|er|e|n|en", y[len(x):]):
        return True
    return (len(x) >= 6 and len(y) - len(x) <= 1
            and x[0] == y[0] and x[-1] == y[-1] and lev1(x, y))


def tok_eq(a: str, b: str) -> bool:
    if exact_tok(a, b):
        return True
    if len(a) >= 6 and len(b) >= 6 and abs(len(a) - len(b)) <= 2 and (a.startswith(b) or b.startswith(a)):
        return True
    p = 0
    lim = min(len(a), len(b))
    while p < lim and a[p] == b[p]:
        p += 1
    return p >= 5


def player_tag(name: str) -> str:
    """Hráč v zátvorke pri esports („Chelsea (Hurricane)“) alebo normalizovaný kód krajiny `cc:sa`."""
    m = _W1_PLAYER_TAG_RE.search(str(name or ""))
    if not m:
        return ""
    t = m.group(1).strip().lower()
    if t in _W1_CC:
        return f"cc:{_W1_CC[t]}"
    return "" if _W1_TAG_IGNORE_RE.match(t) else t


@lru_cache(maxsize=65_536)
def canonical_tokens(name: str, kind: str = "team") -> tuple[str, ...]:
    """Kanonické tokeny mena pre P1/P5 matching (zachováva iniciály pre osoby; pre tímy čistí stop-slová)."""
    cn = re.sub(r"\bu (\d{2})\b", r"u\1", canon_name(name))
    raw_toks = [t for t in cn.split() if t]
    if kind in ("person", "pair"):
        return tuple(t for t in raw_toks if not _W1_MARKER_WORD.match(t))
    toks = [t for i, t in enumerate(raw_toks)
            if (t not in _W1_STOP or (t == "v" and i == len(raw_toks) - 1 and i > 0))
            and not _W1_MARKER_WORD.match(t)]
    non_gen = [t for t in toks if t not in _W1_GENERIC and len(t) > 1]
    if len(non_gen) >= 2:
        return tuple(non_gen)
    if toks:
        return tuple(toks)
    return tuple(t for t in raw_toks if t in {"nxt", "ares", "talent", "rising"})


def _gk(t: str) -> str:
    return {"utd": "united", "dinamo": "dynamo", "sport": "sports", "junior": "juniors"}.get(t, t)


def _join_adjacent(x: list[str], y: list[str]) -> list[str]:
    ys = set(y)
    out = list(x)
    i = 0
    while i + 1 < len(out):
        comb = out[i] + out[i + 1]
        if comb in ys:
            out = out[:i] + [comb] + out[i + 2:]
        else:
            i += 1
    return out


def lexical_pair_score(a: str, b: str, *, kind: str = "team",
                       ctx: frozenset[str] = frozenset(),
                       squad_a: _identity.SquadClass | None = None,
                       squad_b: _identity.SquadClass | None = None) -> tuple[int, bool, bool]:
    """Viacjazyčné lexikálne skóre dvoch účastníkov (0–100, is_full, is_near) s P1/P5 vetami.

    Chráni proti:
    - Barcelona vs Barcelona B / Vítkovice vs Vítkovice B / U21 vs senior / ženy vs muži
    - Manchester City vs Manchester United (RIVAL veto)
    - Real Madrid vs Real Sociedad / Dinamo Záhreb vs Dynamo Kyjev (GENERIC-only veto)
    - PSG vs Paris FC / Cedevita Zagreb vs Virtus Zagreb (CITY/ctx veto)
    - Japonsko 1 vs Japonsko 2 (team suffix marker)
    - Plíšková Ka. vs Plíšková Kr. / Wang X. vs Wang Y. / Oracz J. vs Oracz Lukasz (iniciály)
    - Krawietz K./Puetz T. vs Krawietz K. (dvojica vs jednotlivec)
    - Chelsea (Hurricane) vs Chelsea (Holis) (playerTag)
    """
    if _identity.exact_name(a) == _identity.exact_name(b):
        return 100, True, False
    # Dvojice („A/B“): obe strany musia byť dvojice a obaja hráči musia sedieť (v ľubovoľnom poradí)
    slash_a, slash_b = "/" in a, "/" in b
    if kind == "pair" or (kind == "person" and (slash_a or slash_b)):
        if not (slash_a and slash_b):
            return 0, False, False
        pa = [p.strip() for p in a.split("/") if p.strip()]
        pb = [p.strip() for p in b.split("/") if p.strip()]
        if len(pa) != 2 or len(pb) != 2:
            return 0, False, False
        s1 = min(lexical_pair_score(pa[0], pb[0], kind="person")[0],
                 lexical_pair_score(pa[1], pb[1], kind="person")[0])
        s2 = min(lexical_pair_score(pa[0], pb[1], kind="person")[0],
                 lexical_pair_score(pa[1], pb[0], kind="person")[0])
        best = max(s1, s2)
        return best, best >= 90, False

    sa_cls = squad_a if squad_a is not None else _identity.squad_class_from_text(a)
    sb_cls = squad_b if squad_b is not None else _identity.squad_class_from_text(b)
    if not _identity.squad_strict_compatible(sa_cls, sb_cls, kind=kind):
        return 0, False, False
    if kind == "team" and _identity.team_suffix_marker(a) != _identity.team_suffix_marker(b):
        return 0, False, False

    ta, tb = player_tag(a), player_tag(b)
    if ta and tb and ta != tb:
        return 0, False, False
    if (ta.startswith("cc:") and tb and not tb.startswith("cc:")) or (
            tb.startswith("cc:") and ta and not ta.startswith("cc:")):
        return 0, False, False

    raw_ta = canonical_tokens(a, kind)
    raw_tb = canonical_tokens(b, kind)
    solo = kind == "person"
    la = [t for t in raw_ta if len(t) > 1]
    lb = [t for t in raw_tb if len(t) > 1]
    if solo:
        ga = [t for t in la if t not in _W1_GENERIC or t in lb]
        gb = [t for t in lb if t not in _W1_GENERIC or t in la]
        if ga:
            la = ga
        if gb:
            lb = gb
    la = _join_adjacent(la, lb)
    lb = _join_adjacent(lb, la)
    if not la or not lb:
        return 0, False, False

    # Konflikt rozlišujúcich skrátených mien v tenise/TT: „Plíšková Ka.“ vs „Plíšková Kr.“
    if solo:
        # Kontrola 2-písmenových skratiek krstného mena s bodkou v pôvodnom mene (Ka. vs Kr.)
        abbr_a = [m.lower() for m in re.findall(r"\b([A-Za-zÀ-ž]{1,2})\.", a)]
        abbr_b = [m.lower() for m in re.findall(r"\b([A-Za-zÀ-ž]{1,2})\.", b)]
        if abbr_a and abbr_b:
            if not any(x == y or x.startswith(y) or y.startswith(x) for x in abbr_a for y in abbr_b):
                return 0, False, False
        # Jednopísmenové iniciály vs celé krstné meno / druhá iniciála
        ia = [t for t in raw_ta if len(t) == 1]
        ib = [t for t in raw_tb if len(t) == 1]
        if ia and ib and not (set(ia) & set(ib)):
            return 0, False, False
        for x_ini, lx, ly in ((ia, la, lb), (ib, lb, la)):
            if x_ini and not ([t for t in (ib if x_ini is ia else ia)]):
                rest_x = [t for t in lx if not any(tok_eq(t, u) for u in ly)]
                rest_y = [t for t in ly if not any(tok_eq(t, u) for u in lx)]
                if not rest_x and rest_y and not any(t[0] in x_ini for t in rest_y):
                    return 0, False, False
        # Dve celé krstné mená rovnakého priezviska musia sedieť („Oracz Jacek“ vs „Oracz Lukasz“)
        unmatched_a = [t for t in la if not any(tok_eq(t, u) for u in lb)]
        unmatched_b = [t for t in lb if not any(tok_eq(t, u) for u in la)]
        if unmatched_a and unmatched_b:
            if not any(x.startswith(y) or y.startswith(x) for x in unmatched_a for y in unmatched_b):
                return 0, False, False

    s, l = (la, lb) if len(la) <= len(lb) else (lb, la)
    hits = [t for t in s if any(tok_eq(t, u) for u in l)]
    if not hits:
        return 0, False, False
    # Presné čísla v menách klubov (okrem už normalizovaného veku) nesmú byť v rozpore (napr. 04 vs 05)
    if not solo:
        da = {t for t in la if any(c.isdigit() for c in t)}
        db = {t for t in lb if any(c.isdigit() for c in t)}
        if da != db:
            return 0, False, False
    if not any(len(t) >= 3 or (len(t) == 2 and (any(c.isdigit() for c in t) or len(s) == 1 or solo))
               for t in hits):
        return 0, False, False
    # Len generické slovo nestačí („Real Madrid“ vs „Real Sociedad“, „Dinamo Záhreb“ vs „Dynamo Kyjev“)
    if not any(t not in _W1_GENERIC for t in hits) and (
            any(t not in _W1_GENERIC for t in s) or any(t not in _W1_GENERIC for t in l)):
        return 0, False, False

    own_s = [t for t in s if t not in hits]
    own_l = [u for u in l if not any(tok_eq(t, u) for t in s)]

    # RIVAL veto: zdieľajú rozlišujúce slovo/mesto, ale zvyšky sú konkurenčné klubové značky
    # (Manchester City vs Manchester United, Inter Milan vs AC Milan, Real Madrid vs Real Sociedad)
    if own_s and own_l:
        rs = [_gk(t) for t in own_s]
        rl = [_gk(u) for u in own_l]
        if all(t in _W1_RIVAL for t in rs) and all(u in _W1_RIVAL for u in rl) and not (set(rs) & set(rl)):
            return 0, False, False
        # Spoločné mesto + každá strana má vlastné ne-generické odlišné slovo (PSG vs Paris FC,
        # Cedevita Zagreb vs Virtus Zagreb)
        def _is_place(tok: str) -> bool:
            return tok in _W1_CITY or tok in ctx
        if all(_is_place(t) for t in hits) and (
                any(not _is_place(t) and t not in _W1_GENERIC for t in own_s)
                and any(not _is_place(u) and u not in _W1_GENERIC for u in own_l)):
            return 0, False, False
        # Špeciálne: „Paris Saint Germain“ (PSG) vs „Paris FC“ — po odstránení stop-slova „fc“ ostáva „paris“
        # na jednej strane a („saint“, „germain“) na druhej strane! Ak je JEDINÝ hit mesto a druhá strana má
        # ne-generické klubové rozlišovacie slovo („germain“) zatiaľ čo kratšia strana je iba holé mesto + FC:
        if len(hits) == 1 and hits[0] in _W1_CITY and any(t in _W1_RIVAL for t in own_s + own_l):
            return 0, False, False

    # Zdieľaný hit je len mesto (napr. „Paris FC“ vs „Paris Saint-Germain“, „AC Milan“ vs „Inter Milan“):
    # ak kratšia strana sama nesie klubovú značku (FC/AC/SC...) a dlhšia má vlastné rozlišovacie slovo, sú to dva kluby.
    if not solo and len(hits) == 1 and hits[0] in _W1_CITY and (own_s or own_l):
        short_raw = a if len(la) <= len(lb) else b
        short_has_club = any(w in _W1_STOP for w in canon_name(short_raw).split())
        extra_words = own_s + own_l
        if short_has_club and any(w not in _W1_CITY and w not in _W1_GENERIC for w in extra_words):
            return 0, False, False
        if short_has_club and any(_gk(w) in _W1_RIVAL for w in extra_words):
            return 0, False, False

    # ctx veto: zdieľané slová sú výlučne kontextové (nesú ich oba tímy zápasu, napr. Tel Aviv)
    if ctx and all(t in ctx for t in hits):
        fa = [t for t in canon_name(a).split() if len(t) > 1 and t not in _W1_STOP and not _W1_MARKER_WORD.match(t)]
        fb = [t for t in canon_name(b).split() if len(t) > 1 and t not in _W1_STOP and not _W1_MARKER_WORD.match(t)]
        if any(not any(exact_tok(t, u) for u in fb) for t in fa) or any(
                not any(exact_tok(t, u) for u in fa) for t in fb):
            return 0, False, False

    # „AS Rím“ (roma) vs „Rimini“ (rimini): krátky token nesmie prefixovo lícovať nesúvisiace slovo
    def _sk(w: str) -> str:
        return (w.replace("zh", "z").replace("ch", "c").replace("sh", "s").replace("kh", "h")
                .replace("y", "i").replace("j", "i").replace("w", "v"))
    near = any(
        t[0] == u[0] and (t[:2] == u[:2] or min(len(t), len(u)) <= 3)
        for t in map(_sk, own_s) for u in map(_sk, own_l)
    )
    eff_s = [t for t in s if any(tok_eq(t, u) for u in l) or t not in ctx or t in _W1_GENERIC] if ctx else s
    eff_l = [t for t in l if any(tok_eq(t, u) for u in s) or t not in ctx or t in _W1_GENERIC] if ctx else l
    den = max(1, min(len(eff_s), len(eff_l)))
    weight = sum(1.0 if any(exact_tok(t, u) for u in l) else 0.5 for t in hits)
    exact_cnt = sum(1 for t in hits if any(exact_tok(t, u) for u in l))
    ratio = min(1.0, weight / den)
    # Thin match check: len 1 ne-úplné slovo bez blízkeho zvyšku pri nezhodných slovách oboch strán
    if not solo and ratio < 1.0 and exact_cnt < 2 and not near and own_s and own_l:
        return 0, False, False
    if ratio >= 0.999 and not own_s and not own_l:
        score = 98 if exact_cnt == len(s) else 94
    elif ratio >= 0.999:
        # Containment (kratší plne obsiahnutý v dlhšom, napr. „Olympiakos“ ⊂ „Olympiacos Piraeus“)
        score = 90 if exact_cnt == len(s) else 82
    else:
        score = int(round(60 + 30 * ratio))
    if score < 60:
        return 0, False, False
    return min(98, score), (ratio >= 0.999 and exact_cnt >= 1), near


# P6: Športovo adaptívne časové okná pre diagnostických kandidátov (v sekundách).
# Nikdy samy osebe nepotvrdzujú identitu – len riadia generovanie kandidátov bez FP na TT/esports/baseball.
_NO_WIDE_SPORTS = frozenset({"tabletennis", "table-tennis", "esports", "baseball"})
_WIDE_SPORTS = frozenset({"soccer", "handball", "volleyball", "futsal", "floorball", "rugby", "american_football"})
_MID_SPORTS = frozenset({"tennis", "badminton"})
_MED60_SPORTS = frozenset({"icehockey", "basketball"})


def sport_window_sec(sport: str, *, strong_both: bool = False,
                     youth_or_women: bool = False, base_sec: int = 1200) -> int:
    """Povolená odchýlka výkopu pre daný šport a silu zhody oboch strán."""
    sp = (sport or "").lower()
    base = max(300, int(base_sec))
    if sp in _NO_WIDE_SPORTS:
        return min(base, 1200)
    if not strong_both:
        return base
    if sp in _MID_SPORTS or youth_or_women:
        return max(base, 4500)      # 75 min
    if sp in _WIDE_SPORTS:
        return max(base, 10800)     # 3 h (len pri plnej zhode oboch strán)
    if sp in _MED60_SPORTS:
        return max(base, 3600)      # 60 min (nie 3 h kvôli doubleheaderom / odvetám)
    return base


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


def _similarity(a: str, b: str, v2: bool, soft: bool = False) -> float:
    # cache až nad normalizovanými menami: varianty písania (veľkosť, diakritika) zdieľajú výpočet a pri
    # 100 knihách sa pracovná množina vojde do cache (surové kľúče ~1,9 M/cyklus LIVE ju cyklicky vytláčali)
    return _sim_normed(_normalize(a, v2), _normalize(b, v2), v2, soft)


@lru_cache(maxsize=2_000_000)
def _sim_normed(na: str, nb: str, v2: bool, soft: bool) -> float:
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


def _copy(ev: Event, *, snapshot: bool = False) -> Event:
    """Zdieľaj len nemenný snapshot pri skladaní skupiny; na úpravy vždy vlastné zoznamy."""
    out = copy.copy(ev)
    if snapshot and type(ev.markets) is SnapshotMarkets:
        return out
    out.markets = {m: {o: list(q) for o, q in outs.items()} for m, outs in ev.markets.items()}
    return out

def _swap_sides(ev: Event) -> None:
    """Prehodí domácich a hostí vrátane kurzov (pre prípad, že zdroj ich má naopak)."""
    ev.home, ev.away = ev.away, ev.home
    if ev.participant_ids:
        ev.participant_ids = ev.participant_ids[::-1]
    ev.detach_markets()
    ev.markets = {swapped_key(key): {swapped_outcome(key, o): qs for o, qs in out.items()}
                  for key, out in ev.markets.items()}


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


# WP1.1: marža medzi súčtom skóre "same" a "swapped"; pod ňou je orientácia neistá ('unknown').
#shortcut: hodnota 0.2 je medzná, kalibruje sa na označených dátach v WP0.6
ORIENT_MARGIN = 0.2
# Najviac hypotéz na jeden zápas (plán 8.4); prebytok sa spočíta do decisions, nepadá ticho.
MAX_HYPOTHESES = 3


def _tier3_on() -> bool:
    """MATCH_TIER3=1: vrstva 3 (dôkazový model) rozhoduje aktívne v v2 normalizácii.
    0 = fáza 1 (pôvodné pravidlá _decide) – tier 3 beží len v tieni (WP2.C/brána 11.6.2)."""
    from . import config
    return bool(getattr(config, "MATCH_TIER3", False))


def _squad(ev: Event) -> tuple:
    """(druh, trieda domácich, trieda hostí) – trieda z mena doplnená súťažou.
    Meno sa najprv normalizuje (krajina + číslo = U-reprezentácia: „Belgicko 19“),"""
    # vek z NORMALIZOVANÉHO mena („Belgicko 19“ -> „belgicko u19“), pohlavie/rezerva z PÔVODNÉHO
    # zápisu („K.W.“ je iniciála, nie ženy; normalization by „w“ na konci vyrobila falošne).
    # Nález 11: rezervné značky (B/II/2…) patria len tímu – u osoby je „B.“ iniciála mena
    # („Haddad Maia B.“ = „Beatriz Haddad Maia“), trieda osoby preto bez rezervy.
    # Čistá funkcia vstupov (nález 6) -> memoization podľa polí, nie id() objektu.
    return _squad_fields(ev.sport, ev.home, ev.away, ev.league)


@lru_cache(maxsize=200_000)
def _squad_fields(sport: str, home: str, away: str, league: str) -> tuple:
    nh, na = _normalize(home, False), _normalize(away, False)
    kind = _identity.participant_kind(home, away, sport)
    comp = _identity.squad_class_from_text(_identity.strip_division(league))   # nález 11: divízia nie je trieda tímu
    sh = _age_only(nh).fill(comp)
    sa = _age_only(na).fill(comp)
    if kind == "team":                    # rezerva/pohlavie z mena len u tímu (F11)
        sh = sh.fill(_identity.squad_class_from_text(home))
        sa = sa.fill(_identity.squad_class_from_text(away))
    return (kind, sh, sa)


def _decide(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool | None = None) -> tuple:
    """Rozhodnutie páru s detailom (nález 6): (rel pre merge, detail pre hypotézy).
    detail = ("veto", dôvod vetá) alebo ("rel", 'same'/'swapped'/'unknown'/None)."""
    v2 = _v2(v2)
    veto = _hard_veto(a, b, time_tol)
    if veto:
        return None, ("veto", veto)
    rel = _names_relation(a, b, threshold, time_tol, v2)
    return (None if rel == "unknown" else rel), ("rel", rel)


def same_event(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool | None = None) -> str | None:
    """Vráti 'same', 'swapped' alebo None (rôzny zápas).

    WP1.1: obe orientácie vyhodnotené; keď OBE vyhovujú bez prevalencie ORIENT_MARGIN,
    nespája sa (vráti None) – pár nechá na provizórnu hypotézu resolve(). WP1.2: známy
    nesúlad triedy súťaže/tímu je veto. WP1.4: LIVE okno platí len pri skutočných začiatkoch;
    skóre sa porovnáva po normalizácii formátu. Externý kontrakt (providers/stake.py): True/None;
    detail rozsudku potrebuje len resolve() cez _decide."""
    return _decide(a, b, threshold, time_tol, v2)[0]


def _age_only(text: str) -> "_identity.SquadClass":
    """Len veková dimenzia z normalizovaného mena (krajinské „Belgicko 19“ = U19)."""
    sc = _identity.squad_class_from_text(text)
    return _identity.SquadClass(age=sc.age)


def _names_veto(a: Event, b: Event) -> str | None:
    """Nález 9: mená musia sediať v NEJAKEJ orientácii skôr, než sa uvažuje gender hypotéza.
    KAŽDÝ účastník musí nájsť partnera na jednej strane; soft cesta (vynechané slovo
    „women“, ak ho má len jedna strana) rovnako ako v _names_relation – inak by ženský
    zápas („Arsenal Women“ vs „Arsenal“, tvrdá podobnosť 0) považoval mená za cudzie.
    0.35 = mäkká hranica doplnených mien (rovnaká ako v _rule_ok)."""
    for ha, wa in ((b.home, b.away), (b.away, b.home)):
        if _pair_ok_v0(a.home, ha) and _pair_ok_v0(a.away, wa):
            return None
    return "names"


def _pair_ok_v0(x: str, y: str) -> bool:
    """Jedna strana mena pre vetu names (F9): ≥ 0.35 (v1 aj v2), na v2 aj soft ženy."""
    return _similarity(x, y, True, False) >= 0.35 or _similarity(x, y, False, False) >= 0.35 \
        or _similarity(x, y, True, True) >= 0.35


def _hard_veto(a: Event, b: Event, time_tol: timedelta) -> str | None:
    """Vetá = rôzny zápas: iný šport/fáza, časové okno, hráčske prezývky, súťažná trieda.
    Nález 9: tvrdé veta (mená, súťaž/krajina, trieda, iniciály) bežia PRED gender hypotézou –
    ženy bez značky sú kandidát len pre ten istý pár tímov, nie pre akékoľvek dve zápasy."""
    if a.sport != b.sport or a.live != b.live:
        return "sport_or_phase"
    diff = abs(a.start - b.start)
    if a.live:
        # WP1.4: časová brána v LIVE keď OBE strany vedia skutočný začiatok (legacy si ho vymýšľa)
        if a.start_real and b.start_real and diff > LOOSE_TIME.get(a.sport, time_tol):
            return "time_window"
    elif diff > LOOSE_TIME.get(a.sport, time_tol):
        return "time_window"
    # Virtuálný futbal („Real Madrid (pimchik)“): tí istí hráči hrajú každých ~10 min, raz doma, raz vonku,
    # a „(GHOST)“ je iný hráč. Prezývka musí sedieť; v prematche navyše čas do 3 min (WP1.4: kontrola aj v LIVE).
    if a.sport == "esports" and (_has_tags(a) or _has_tags(b)):
        if not a.live and diff > timedelta(minutes=3):
            return "time_window"
        if not _tags_ok(a, b):
            return "player_tag"
    # WP1.2: známy nesúlad súťažnej triedy = veto („Slavia Praha U-21“ vs „Slavia Praha“). Bez
    # značky je tím SENIOR (ženy/B/U19 nie sú) – preto u-21 vs neoznačení seniori JE nesúlad.
    # Ženy sú výnimkou: 88/1567 tímových zápasov má značku LEN v súťaži, meno ju nevie; ženy
    # proti priamemu mužskému zápisu bez súťaže teda nie sú veto, len hypotéza (resolve()).
    ca, cb = _squad(a), _squad(b)
    same_squad = (_squad_side_ok(ca[1], cb[1], a.home, b.home)
                  and _squad_side_ok(ca[2], cb[2], a.away, b.away))
    swap_squad = (_squad_side_ok(ca[1], cb[2], a.home, b.away)
                  and _squad_side_ok(ca[2], cb[1], a.away, b.home))
    if not same_squad and not swap_squad:
        return "squad_class"
    # M7/plán 6.C: rozdielna KRAJINA v názve súťaže = veto („Cerro“ v Uruguaji vs
    # „Cerro Porteno“ v Paraguaji). Krajinu vedia slovníky COUNTRIES_CS/_COUNTRY_EN.
    ga, gb = _league_countries(a.league), _league_countries(b.league)
    if ga and gb and ga.isdisjoint(gb):
        return "competition"
    if _names_veto(a, b):
        return "names"
    # WP1.1: iniciály toho istého priezviska sú rozdielne osoby (Pliskova Ka. vs Pliskova Kr.).
    # Rovnaké MNOŽINY mien („Zverev A./M.“ vs „Zverev M./A.“) = ten istý pár ľudí – konflikt
    # neplatí, orientáciu rieši _names_relation (vráti „unknown“).
    # druh účastníka posudzujú OBE strany: veto nesmie závisieť od poradia argumentov
    # (inak greedy poradie zdrojov / cache vrstvy 2 menia skupiny)
    if "person" in (ca[0], cb[0]) and frozenset(map(_norm_person, (a.home, a.away))) != \
            frozenset(map(_norm_person, (b.home, b.away))):
        for x, y in ((a.home, b.home), (a.home, b.away), (a.away, b.home), (a.away, b.away)):
            if _initials_conflict(x, y):
                return "initials"
    # WP1.2 / nález 9: pohlavie vie len jedna strana (ženy vs muži bez značky) – nikdy nie je
    # potvrdené, ALE len keď mená aj súťaž už prešli tvrdými vetami vyššie; resolve() z tejto
    # dvojice spraví hypotézu ambiguous_event.
    if "team" in (ca[0], cb[0]):
        for ha, hb in ((ca[1], cb[1]), (ca[2], cb[2])):
            if (ha.gender == "women") != (hb.gender == "women"):
                return "gender_ambiguous"
    return None


def _squad_conflict(x, y) -> bool:
    """WP1.2: vek/rezerva – neznačené meno ZNAMENÁ seniorov (u19/b/youth nie sú), preto
    „U-21“ vs „Slavia“ je nesúlad. Pohlavie výnimkou: ženy sú často označené len súťažou
    (88/1567 v záznamoch), takže women vs neznačení nie je veto – rieši to resolve()."""
    if x.age != y.age and _SENIOR in (_age_rank(x), _age_rank(y)):
        return True
    if x.reserve != y.reserve and _SENIOR in (_res_rank(x), _res_rank(y)) and x.age == "unknown":
        return True   # vek u19/značka youth je odvodená – nespôsobuje spor
    return x.gender != y.gender and x.gender != "unknown" and y.gender != "unknown"


def _squad_side_ok(x, y, name_a: str, name_b: str) -> bool:
    """Konflikt triedy jednej strany páru. Keď aliasová normalizácia obidve mená zjednotí
    („Transilvania Sport Academy“ = „Transilvania Acad.“ cez slovníkový prepis), zvyšná
    značka z pôvodného zápisu je fantóm – ide o jeden klub. Inak platí bežný nesúhad
    (regresia kurátorských alias testov 12. 11.: značky nález 11 číta z pôvodných mien)."""
    if _normalize(name_a, False) == _normalize(name_b, False):
        return True
    return not _squad_conflict(x, y)


_SENIOR = "senior"
_AGE_ORDER = {f"u{n}" for n in range(15, 24)}


@lru_cache(maxsize=50_000)
def _league_countries(league: str) -> frozenset:
    """Krajiny spoznané v názve súťaže („Paraguay Primera“ -> paraguay). Prázdna = nič nevieme.
    Čistá funkcia reťazca (nález 6) -> cache; frozenset pre zdieľanie bez mutácií."""
    if not league:
        return frozenset()
    out = set()
    for word in league.replace("-", " ").split():
        if _is_country(word):
            out.add(_normalize(word, False))
            continue
        plain = _normalize(word, False)
        if plain and _is_country(plain):
            out.add(plain)
    # poradie slov ujednotené: „Sev.Macedónsko“ -> „macedonia north“, „Macedónsko“ -> „north macedonia“
    return frozenset(" ".join(sorted(c.split())) for c in out)


def _norm_person(name: str) -> str:
    return _normalize(name, True)


def _initials_conflict(x: str, y: str) -> bool:
    """WP1.1: rovnaké priezvisko, ale INÉ iniciály krstných mien = dvaja rôzni ľudia.
    „Pliskova Ka.“ -> „ka pliskova“: iniciála je krátke slovo (≤ 2 znaky) pred priezviskom."""
    tx, ty = _normalize(x, True).split(), _normalize(y, True).split()
    if len(tx) < 2 or len(ty) < 2 or tx[-1] != ty[-1]:
        return False
    ix = {t for t in tx[:-1] if len(t) <= 2}
    iy = {t for t in ty[:-1] if len(t) <= 2}
    # „Tu L.“ vs „Tu, Li“: krátke krstné meno („li“) nie je iná iniciála, ak jedna je predponou druhej
    return bool(ix and iy) and not any(p.startswith(q) or q.startswith(p) for p in ix for q in iy)


def _age_rank(c) -> str:
    return c.age if c.age != "unknown" else _SENIOR


def _res_rank(c) -> str:
    return c.reserve if c.reserve != "unknown" else _SENIOR


def _names_relation(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool) -> str | None:
    """Orientácia s maržou (WP1.1), dvojice ako dvaja ľudia (WP1.3), skóre v LIVE (WP1.4).
    Nález 1: LIVE skóre sa porovnáva AŽ v zvolenej orientácii – strany mapované na seba,
    až potom sa rozhoduje o spojení (inak 1:0 vs prehodené 1:0 prejde ako zhoda)."""
    diff = abs(a.start - b.start) if not a.live else timedelta(0)
    loose = diff > time_tol
    kind = _squad(a)[0]
    same = (_pair_score(a.home, b.home, kind, v2, False), _pair_score(a.away, b.away, kind, v2, False))
    swapped = (_pair_score(a.home, b.away, kind, v2, False), _pair_score(a.away, b.home, kind, v2, False))
    ok_same = _rule_ok(a, same, threshold, diff, loose, v2)
    ok_swapped = _rule_ok(a, swapped, threshold, diff, loose, v2)
    if not ok_same and not ok_swapped and v2 and not a.live and diff <= timedelta(minutes=5):
        # v2 „mäkké ženy“: ženy má len jedna strana a druhá bez označenia -> slovo sa vynechá (rovnaký čas)
        same = (_pair_score(a.home, b.home, kind, v2, True), _pair_score(a.away, b.away, kind, v2, True))
        swapped = (_pair_score(a.home, b.away, kind, v2, True), _pair_score(a.away, b.home, kind, v2, True))
        ok_same, ok_swapped = _rule_ok(a, same, threshold, diff, loose, v2), _rule_ok(a, swapped, threshold, diff, loose, v2)
    if not ok_same and not ok_swapped and kind == "pair":
        # WP1.3: dvojica = dvaja ľudia; OBE osoby musia sedieť na tej istej strane
        if _doubles_ok(a.home, b.home, v2) and _doubles_ok(a.away, b.away, v2):
            ok_same = True
        elif _doubles_ok(a.home, b.away, v2) and _doubles_ok(a.away, b.home, v2):
            ok_swapped = True
    if not ok_same and not ok_swapped:
        return "unknown" if _plausible(a, b, threshold, kind, v2) else None
    if ok_same and ok_swapped:
        # WP1.1: rovnaké MENÁ na oboch stranách, ALE v inom poradí („Zverev A./M.“ vs
        # „Zverev M./A.“, „Austria – Australia“ naopak) – z mien nie je zistiteľné, ktorý
        # ktorý je. Úplne identické mená (obe zápasy rovnako) sú jednoznačné: poradie sedí.
        if (_normalize(a.home, v2), _normalize(a.away, v2)) == \
                (_normalize(b.home, v2), _normalize(b.away, v2)):
            rel = "same"
        else:
            na, nb = {_normalize(a.home, v2), _normalize(a.away, v2)}, {_normalize(b.home, v2), _normalize(b.away, v2)}
            if na == nb:
                return "unknown"
            ss, sv = sum(same), sum(swapped)
            if abs(ss - sv) < ORIENT_MARGIN:
                return "unknown"            # WP1.1: obe orientácie vyhovujú s rovnakou silou
            rel = "same" if ss > sv else "swapped"
    else:
        rel = "same" if ok_same else "swapped"
    if a.live and _score_ok(a, b, rel) is False:
        return None                     # WP1.4/nález 1: iné skóre PO voľbe orientácie = staré dáta; nespájať
    return rel


def _pair_score(x: str, y: str, kind: str, v2: bool, soft: bool) -> float:
    """Podobnosť jednej strany; dvojica = NIEčlenské skóre oboch osôb (WP1.3: obaja musia
    sedieť), celé meno ako jeden reťazec by spojilo rôznych partnerov (M2/R8)."""
    if kind == "pair" and "/" in x and "/" in y:
        return _doubles_sim(x, y, v2, soft)
    return _similarity(x, y, v2, soft)


def _doubles_sim(x: str, y: str, v2: bool, soft: bool) -> float:
    """Dvojica A/B proti C/D: lepšie z priradení A–C,B–D a A–D,B–C (obe osoby musia sadnúť)."""
    px, py = _identity.split_doubles(x), _identity.split_doubles(y)
    if len(px) != 2 or len(py) != 2:
        return _similarity(x, y, v2, soft)
    one = min(_similarity(px[0], py[0], v2, soft), _similarity(px[1], py[1], v2, soft))
    two = min(_similarity(px[0], py[1], v2, soft), _similarity(px[1], py[0], v2, soft))
    return max(one, two)


def _doubles_ok(x: str, y: str, v2: bool) -> bool:
    """Obe osoby dvojice musia sedieť (≥ 0.95 cez osoby); inak rôzni partneri (WP1.3)."""
    return _doubles_sim(x, y, v2, False) >= 0.95


def _rule_ok(a: Event, scores: tuple[float, float], threshold: float, diff: timedelta, loose: bool, v2: bool) -> bool:
    """Pôvodné OR-vetvy pravidiel (plán 5.1) na dvojici skóre jednej orientácie."""
    s1, s2 = scores
    if loose:
        # tenis: hráč nehrá dvakrát za deň s tým istým súperom -> 0.9 ("Coleman Wong" = "Wong Chak Lam Coleman");
        # v2: aj doplnené meno („Leotar“ = „Leotar Trebinje“). Markery (ženy, B, U19) overila similarity.
        need = 0.9 if a.sport == "tennis" else 0.95
        if s1 >= need and s2 >= need:
            return True
        if v2 and max(s1, s2) >= 0.95 and min(s1, s2) >= 0.9 and not (a.sport == "soccer" and diff > FAR_TIME):
            return True
        return False
    exact = not a.live and diff <= timedelta(minutes=5)
    strong = a.home if s1 >= s2 else a.away
    return (s1 >= threshold and s2 >= threshold) or (max(s1, s2) >= 0.95 and min(s1, s2) >= 0.5) \
        or (exact and max(s1, s2) >= 0.9 and min(s1, s2) >= 0.55) \
        or (exact and max(s1, s2) >= 0.95 and min(s1, s2) >= 0.35 and len(_normalize(strong, v2)) >= 6)


def _score_ok(a: Event, b: Event, rel: str = "same") -> bool | None:
    """Zhoda skóre po normalizácii formátu (WP1.4) a vo ZVOLENEJ orientácii (nález 1):
    pri „swapped“ sa prehodí skóre druhej strany, aby sedeli rovnaké strany zápasu.
    None = aspoň jedna strana bez skóre (nevieme porovnať)."""
    sa, sb = _norm_score(a.score), _norm_score(b.score)
    if sa is None or sb is None:
        return None
    return sa == (sb[::-1] if rel == "swapped" else sb)


def _norm_score(score: str | None) -> tuple[int, ...] | None:
    """„1-0“ = „1:0“ = (1, 0). Prvé dve čísla; None bez skóre alebo v nezrozumiteľnom formáte."""
    if not score:
        return None
    parts = re.findall(r"\d+", score)
    return tuple(int(p) for p in parts[:2]) if len(parts) >= 2 else None


def _plausible(a: Event, b: Event, threshold: float, kind: str, v2: bool) -> bool:
    """Mená sú blízko, ale žiadna orientácia nesplnila pravidlá – kandidát na AMBIGUOUS."""
    return max(_pair_score(a.home, b.home, kind, v2, False), _pair_score(a.home, b.away, kind, v2, False)) >= threshold \
        and max(_pair_score(a.away, b.away, kind, v2, False), _pair_score(a.away, b.home, kind, v2, False)) >= threshold



# ===================== Tier 3: dôkazový model (WP2.C, plán 6.C) =====================
# Dôkaz E4..E0 na jednu stranu mena (sekcia 6.C); rozhodnutie páru z dvoch dôkazov,
# korobory (čas, súťaž, LIVE skóre) a marže vzájomného najlepšieho kandidáta.
# Kalibrované na kurátorskom zlatom súboru [M]: pozitívy merané empiricky [M]
# (docs/matching-baseline.md §2) — hranice 0.999/0.90/0.75/0.35 sú odvodené z nich.

E4, E3, E2, E1, E0 = 4, 3, 2, 1, 0

# WP2.B3: register aliasov (tier 2 / entity) – nastavuje resolve() pred párovaním;
# None = bez registra (stateless), aliasy sa nekontrolujú ani neučia
_STORE = None

_GENERIC_TOKENS = {"sc", "ec", "cs", "cf", "ca", "cd", "afc", "if", "ac", "fc", "fk", "sk",
                    "bk", "hk", "nk", "usp", "utd", "ssd", "asd", "sd", "de", "clube", "volei",
                    "esporte", "hove", "sand", "uc", "vc", "kk", "b", "c", "united", "municipal"}


def _strip(t: tuple) -> tuple:
    """Tokeny bez normalizačných značiek štátov („zzpr“) – tie sú artefakt, nie identita."""
    return tuple(x for x in t if not x.startswith("zz"))


def _distinctive(t: tuple, other: tuple) -> tuple:
    """Tokeny jednej strany bez partnera v druhej – kandidáti na rozlíšenie tímov."""
    return tuple(x for x in _strip(t) if x not in _strip(other))

def _evidence(x: str, y: str, v2: bool, sp: str = "") -> int:
    """Dôkaz jednej strany mena (E4..E0, plán 6.C); čistá funkcia mien.
    E4 presná zhoda po normalizácii (alebo alias jednej entity, WP2.B3 –
    sp = šport, bez neho sa aliasy nekontrolujú); E3 silná (iniciály/skratka/
    preklad/číslo, ≥0.90); E2 superset s neznámym (mestským) doplnkom alebo
    fuzzy ≥0.75; E1 slabá bez konfliktného jadra; E0 konflikt."""
    na, nb = _normalize(x, v2), _normalize(y, v2)
    if not na or not nb:
        return E0
    if na == nb:
        return E4                          # aliasy/slovník mená zjednotili – jeden klub (CLUB_ALIASES)
    if sp and _STORE is not None and _STORE.alias_e4(sp, na, nb):
        return E4                          # WP2.B3: naučený alias entity – dôveryhodné E4
    s = _similarity(x, y, v2, False)
    ta, tb = tuple(na.split()), tuple(nb.split())
    # nález 11: trieda tímu smie vyhodnotiť IBA tím – u osoby je „B.“/„M.“ iniciála mena
    # („Haddad Maia B.“ = „Beatriz Haddad Maia“), nie rezerva. Osobou je pár len vtedy,
    # keď vyzerajú obe mená (inak by „Slavia B“ vs „Slavia“ stratilo B-veto cez token „b“);
    # v tenise a spol. stačí jedno („Beatriz Haddad Maia“ celé meno bez iniciály, F11).
    lx, ly = _identity._looks_person(x), _identity._looks_person(y)
    kind = "person" if (lx and ly) or ((lx or ly) and sp in ("tennis", "tabletennis", "badminton")) else "team"
    if kind == "team":
        ca = _identity.squad_class_from_text(na).fill(_identity.squad_class_from_text(x))
        cb = _identity.squad_class_from_text(nb).fill(_identity.squad_class_from_text(y))
    else:
        ca = _identity.SquadClass(gender=_identity.squad_class_from_text(x).gender,
                                  age=_identity.squad_class_from_text(x).age)
        cb = _identity.SquadClass(gender=_identity.squad_class_from_text(y).gender,
                                  age=_identity.squad_class_from_text(y).age)
    if _squad_conflict_ev(ca, cb):
        return E0                          # trieda != trieda (ženy/B/U19); neznační = seniori (WP1.2)
    if s <= 0.0 and ca.gender != cb.gender and (ca.known() or cb.known()):
        return E1                          # ženy vs neoznačení: mená rovnaké, pohlavie neisté (resolve -> hypotéza)
    if s >= 0.999:
        return E4
    if _initials_conflict(x, y):
        return E0                          # Pliskova Ka. vs Kr. – dvaja ľudia (WP1.1)
    da, db = _distinctive(ta, tb), _distinctive(tb, ta)
    if s >= 0.90:
        # silná zhoda; benignné doplnky (org/číslo/inflexia/iniciála) = E3, neznámy doplnok (mesto
        # aj identita ako „Cerro Porteno“) = E2 – plán 6.C examples: R2 je E4+E2
        benign = (not da or all(_benign(t, tb) for t in da)) and \
                 (not db or all(_benign(t, ta) for t in db))
        return E3 if benign else E2
    if _contained(ta, tb, v2) or _contained(tb, ta, v2):
        return E2 if (not da or all(_benign(t, tb) for t in da)) and \
                     (not db or all(_benign(t, ta) for t in db)) else E1
    return _evidence_fuzzy(ta, tb, s, True)


def _squad_conflict_ev(a: "_identity.SquadClass", b: "_identity.SquadClass") -> bool:
    """Konflikt triedy pre dôkaz: porovnávajú sa RANKY ako v _squad_conflict – neznačené
    meno = SENIOR. u19 vs u21 je teda konflikt (obe známe, rôzne), rovnako b vs youth;
    pohlavie necháva na gender-ambiguous cestu (ženy sú často len v súťaži, WP1.2)."""
    if _age_rank(a) != _age_rank(b):
        return True
    if _res_rank(a) != _res_rank(b) and (a.age == "unknown") == (b.age == "unknown"):
        return True   # vek u19/youth je odvodený značka – nespôsobuje samostatný spor
    return a.gender != "unknown" and b.gender != "unknown" and a.gender != b.gender


def _benign(t: str, other: tuple) -> bool:
    """Je doplnkový token neidentifikačný? (org typ, číslo ročníka, inflexia, iniciála)
    Plán 6.C E2: „organisation type, city, sponsor“. Čísla ročníkov („07“, „96“) sú
    súčasť zápisu klubu; inflexia (+s); krátky token = iniciála rozvinutá v druhom
    mene („Zverev A.“ ~ „Arthur Zverev“)."""
    if t in _GENERIC_TOKENS or t.isdigit() or len(t) < 4:
        return True
    others = [o for o in _strip(other) if len(o) >= 4]
    return any(o.startswith(t) or t.startswith(o) for o in others) or \
        (len(t) >= 4 and any(len(o) < 4 and o and t.startswith(o) for o in other))


def _corrob(a: Event, b: Event, time_tol: timedelta) -> tuple[int, list[str]]:
    """(počet silných korobory, zoznam) – začiatok, súťaž, LIVE skóre (plán 6.C).
    Silná = začiatok do time_tol, zhoda súťaže po normalizácii/krajina, rovnaké skóre
    a hodiny v LIVE. Súťaž konflikt (rovnaký šport, iná krajina) sa neodpočíta –
    o DISTINICT rozhoduje _hard_veto (competition)."""
    diff = abs(a.start - b.start)
    strong = []
    if diff <= time_tol:
        strong.append("start")
    if a.live and _score_ok(a, b, "same") is True or \
            a.live and (_score_ok(a, b, "same") is True or _score_ok(a, b, "swapped") is True):
        strong.append("live_score")
    # ID súťaže je menný priestor JEDNEJ stávkovky („xx437“ vs „ufo:tour:…“) – medzi knihami sa
    # porovnáva názov; prepojenie ID robia až overené kotvy (competition_link z registra)
    ca, cb = (a.league or a.competition_id or ""), (b.league or b.competition_id or "")
    if ca and cb:
        na, nb = _normalize(ca, True), _normalize(cb, True)
        ta = {t for t in na.split() if not t.startswith("zz")}
        tb_ = {t for t in nb.split() if not t.startswith("zz")}
        if na == nb or (ta and ta <= tb_) or (tb_ and tb_ <= ta):
            strong.append("competition")
    if "competition" not in strong and _STORE is not None \
            and _STORE.competition_linked(a.sport, _comp_key(a), _comp_key(b)):
        strong.append("competition_link")
    return len(strong), strong


def _comp_key(ev: Event) -> str:
    """Kľúč súťaže pre prepojenie: „kniha/ID súťaže“ (bez ID názov, napr. Tipos LIVE)."""
    return f"{str(ev.id).split(':', 1)[0]}/{ev.competition_id or ev.league or ''}".replace("|", " ")


def _pair_grades(a: Event, b: Event, v2: bool) -> tuple:
    """(grade_same, grade_swapped): dôkaz oboch strán v každej orientácii (WP2.B3:
    alias entity ráta ako E4 cez register, sp = šport dvojice)."""
    sp = a.sport
    gs = (min(_evidence(a.home, b.home, v2, sp), _evidence(a.away, b.away, v2, sp)),
          max(_evidence(a.home, b.home, v2, sp), _evidence(a.away, b.away, v2, sp)))
    gx = (min(_evidence(a.home, b.away, v2, sp), _evidence(a.away, b.home, v2, sp)),
          max(_evidence(a.home, b.away, v2, sp), _evidence(a.away, b.home, v2, sp)))
    return gs, gx


def _decide_tier3(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool) -> dict:
    """Rozhodnutie páru tierom 3 (plán 6.C): MATCH/AMBIGUOUS/DISTINCT + dôkazy.
    MATCH: obe strany ≥ E3, alebo E3+E2 so silnou NEZÁVISLOU koroborou; orientácia je
    samostatné rozhodnutie s maržou (WP1.1) – „unknown“ znamená MATCH s nejasnou
    orientáciou (provisional, ambiguous_orientation). gender_ambiguous veto znamená
    AMBIGUOUS (ženy vs neoznačení), nie DISTINCT – len keď mená inak sedia."""
    veto = _hard_veto(a, b, time_tol)
    if veto == "gender_ambiguous":
        if _names_relation(a, b, threshold, time_tol, True):
            return {"outcome": "ambiguous", "veto": veto}
        return {"outcome": "distinct", "veto": "names"}
    if veto:
        return {"outcome": "distinct", "veto": veto}
    gs, gx = _pair_grades(a, b, v2)
    n_strong, strong = _corrob(a, b, time_tol)
    # identita: lepšia (min) strana rozhoduje o orientácii dôkazov
    if gs[0] >= gx[0]:
        lo, hi, rel = gs[0], gs[1], "same"
    else:
        lo, hi, rel = gx[0], gx[1], "swapped"
    # orientácia: samostatné rozhodnutie (WP1.1) – marža nad istotu platí aj pri MATCH
    rel_names = _names_relation(a, b, threshold, time_tol, v2)
    orient = rel_names if rel_names in ("same", "swapped") else "unknown"
    ev = {"grades": (lo, hi), "strong": strong, "sport": a.sport}
    independent = [t for t in strong if t != "start"]   # začiatok NIE je nezávislá korobora (R2: dt=0 aj tak ambiguous)
    if lo >= E3:
        return {"outcome": "match", "rel": orient, "evidence": ev}
    if lo == E2 and hi >= E3 and independent:
        return {"outcome": "match", "rel": orient, "evidence": ev}
    if lo >= E2:
        return {"outcome": "ambiguous", "rel": orient, "evidence": ev}
    if lo == E1 and hi >= E4 and strong:
        return {"outcome": "ambiguous", "rel": orient, "evidence": ev}
    return {"outcome": "distinct", "evidence": ev}


def _evidence_fuzzy(ta: tuple, tb: tuple, s: float, allow_weak: bool) -> int:
    """Fuzzy časť dôkazu: E2 nad 0.75; E1 nad 0.35 bez konfliktného jadra; inak E0."""
    if s >= 0.75:
        return E2
    if s >= 0.35 and allow_weak and not _core_conflict(ta, tb):
        return E1
    return E0


def _core_conflict(ta: tuple, tb: tuple) -> bool:
    """Rozdielne identifikačné tokeny (≥4 znaky) na OBOCH stranách bez prefixového
    vzťahu = konflikt („West Ham“ vs „West Bromwich“: ham/bromwich, plán 6.C E0).
    Spoločný token („west“) menátkam nezabrání – práve ten robí prezývky podobnými."""
    xa, xb = {t for t in _strip(ta) if len(t) >= 3 and not t.isdigit()}, \
             {t for t in _strip(tb) if len(t) >= 3 and not t.isdigit()}
    da, db = tuple(xa - xb), tuple(xb - xa)
    if not da or not db:
        return False
    return not any(y.startswith(x) or x.startswith(y) or x in _GENERIC_TOKENS or y in _GENERIC_TOKENS
                   for x in da for y in db)

_TAG = re.compile(r"\(([^)]+)\)")


def _tags(name: str) -> str | None:
    m = _TAG.search(name or "")
    if not m:
        return None
    cleaned = re.sub(r"[^a-z0-9]", "", m.group(1).lower())
    return cleaned or None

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
    return int((ev.native_start if ev.native_start is not None else ev.start.timestamp()) // size)


def member_orientation(ev: Event, member_id: str) -> str | None:
    """Orientácia člena potvrdenej skupiny voči zlúčenému zápasu (WP1.1/K8: _replace_quotes
    ju použije namiesto porovnania mien). None = neznáma; kurzy závislé na stranách sa preskočia.
    Uložené priamo na zápase (Event.orient), nie v tabuľke podľa id() – id sa môže prepožičiavať."""
    return ev.orient.get(member_id)


def _promote(ev: Event, si: int) -> None:
    """Nová samostatná skupina z jedného zdroja; autor je „same“ sám so sebou."""
    ev.members = [ev.id]
    ev.canonical_id = canonical_event_id(ev.members)
    ev.orient = {ev.id: "same"}
    ev.orient_sig = {ev.id: (ev.home, ev.away)}   # nález 2: podpis strán člena pri rozhodnutí


def _join(target: Event, ev: Event, rel: str) -> None:
    """Pridá kurzy ďalšieho člena do potvrdenej skupiny; pri „swapped“ prehodené mená aj kurzy.
    Člen sa nekopíruje: zoznamy kurzov sa pridávajú do vlastných zoznamov skupiny (extend),
    prázdny zoznam trh/výsledok nevytvorí – rovnako ako add_quote po jednom kurze."""
    markets = ev.markets
    swapped = rel == "swapped"
    target.orient[ev.id] = rel
    target.members = sorted(target.members + [ev.id])
    target.canonical_id = canonical_event_id(target.members)
    target.orient_sig = {**getattr(target, "orient_sig", {}), ev.id: (ev.home, ev.away)}   # členov vlastný zápis strán, pred prehodením
    if type(target.markets) is SnapshotMarkets and type(markets) is SnapshotMarkets:
        target.markets = target.markets.join(markets, swapped)
        return
    target.detach_markets()
    if swapped:     # ako _swap_sides: rovnaké kľúče (pri kolízii vyhrá neskorší)
        markets = {swapped_key(key): {swapped_outcome(key, o): qs for o, qs in out.items()}
                   for key, out in markets.items()}
    own = target.markets
    for market, outcomes in markets.items():
        for outcome, quotes in outcomes.items():
            if quotes:
                own.setdefault(market, {}).setdefault(outcome, []).extend(quotes)


def _join_many(target: Event, items: list[tuple[Event, str]]) -> None:
    """Rýchle zlúčenie všetkých ostatných členov skupiny naraz bez medzistavov SnapshotMarkets a SHA1."""
    if not items:
        return
    orient = target.orient
    orient_sig = getattr(target, "orient_sig", None)
    if orient_sig is None:
        orient_sig = {}
        target.orient_sig = orient_sig
    members = list(target.members)
    all_snap = type(target.markets) is SnapshotMarkets
    snap_adds = []
    for ev, rel in items:
        eid = ev.id
        orient[eid] = rel
        orient_sig[eid] = (ev.home, ev.away)
        members.append(eid)
        if all_snap and type(ev.markets) is SnapshotMarkets:
            snap_adds.append((ev.markets, rel == "swapped"))
        else:
            all_snap = False
    members.sort()
    target.members = members
    target.canonical_id = canonical_event_id(members)
    if all_snap:
        target.markets = target.markets.join_many(snap_adds)
        return
    target.detach_markets()
    own = target.markets
    for ev, rel in items:
        markets = ev.markets
        if rel == "swapped":
            markets = {swapped_key(key): {swapped_outcome(key, o): qs for o, qs in out.items()}
                       for key, out in markets.items()}
        for market, outcomes in markets.items():
            for outcome, quotes in outcomes.items():
                if quotes:
                    own.setdefault(market, {}).setdefault(outcome, []).extend(quotes)


def merge_sources(
    sources: list[list[Event]],
    threshold: float = 0.8,
    time_tol: timedelta = timedelta(minutes=15),
    v2: bool | None = None,
    trace: dict | None = None,
    overrides: dict | None = None,
    anchors: dict | None = None,
    prior: dict | None = None,
) -> list[Event]:
    """Zlúči zápasy z viacerých zdrojov do jedného zoznamu.

    Kandidáti sa hľadajú len v rovnakom športe a (prematch) v blízkom čase – index namiesto
    porovnávania každého s každým, takže aj tisíce zápasov sa spárujú za zlomok sekundy.
    Členovia skupiny sa zaznamenajú do members a canonical_id (WP1.7); orientácia člena
    (rozhodnutie párovania) sa uloží na opätovné použitie (WP1.1/K8)."""
    v2 = _v2(v2)
    ov = _norm_overrides(overrides)
    wide = V2_WIDE_SCAN if v2 else WIDE_SCAN
    size = max(60, int(time_tol.total_seconds()))
    merged: list[Event] = []
    used: dict[int, set[int]] = {}        # id(zlúčený zápas) -> z ktorých zdrojov už má zápas
    order: dict[int, int] = {}            # id(zlúčený zápas) -> poradie (prvý nájdený vyhráva)
    index: dict[tuple, list[Event]] = {}
    pindex: dict[tuple, list[Event]] = {}   # prematch (šport, blok, predpona) -> skupiny v poradí vzniku
    gpre: dict[int, frozenset] = {}         # id(skupina) -> predpony jej mien (brána bez LRU pri 100k+ menách)
    names: dict[tuple, list[Event]] = {}  # (šport, meno domácich, meno hostí) – pre zápasy s iným časom
    tier3 = _tier3_on()                   # vrstva 3 hodnotí celý zoznam kandidátov (_assigned_target)
    prior = prior or {}

    def _prom(ev0: Event, si: int, pre: frozenset) -> Event:
        """Nová samostatná skupina + registrácia do indexu (zdieľaná cesta)."""
        ev = _copy(ev0, snapshot=True)
        _promote(ev, si)
        merged.append(ev)
        used[id(ev)] = {si}
        order[id(ev)] = len(merged)
        if ev.live:
            b = _bucket(ev, 900)                             # WP4.1: 15-min blok namiesto jedného kľúča
            index.setdefault((ev.sport, True, b), []).append(ev)
            if not ev.start_real:
                for p in pre:                                # legacy: invertovaný index predpôn
                    index.setdefault((ev.sport, True, "p", p), []).append(ev)
        else:
            b = _bucket(ev, size)
            index.setdefault((ev.sport, False, b), []).append(ev)
            for p in pre:
                pindex.setdefault((ev.sport, b, p), []).append(ev)
            names.setdefault((ev.sport, _normalize(ev.home, v2), _normalize(ev.away, v2)), []).append(ev)
        gpre[id(ev)] = pre
        return ev

    canon: dict[str, Event] = {}           # canonical_id -> skupina (vrstva 2 spojí neskorších členov)
    reg = lambda t: canon.setdefault(t.canonical_id or "", t)  # rastúce kanonické ID -> skupina
    anchor_ids = {x for key in (anchors or {}) for x in key} if anchors else set()
    for si, events in enumerate(sources):
        for ev in events:
            pre = _prefixes(ev.home, ev.away, v2)
            dec = prior.get(ev.id)
            if dec is not None and not (anchor_ids and ev.id in anchor_ids) \
                    and not (ov and any(ev.id in k for k in ov)):
                # WP2.B1 vrstva 2: znovupoužitie O(1), JEDINÝ priechod ako v bezcache
                # behu – skupinu najprv postaví čerstový sken prvého člena (poradie
                # zdrojov a first-match-win ostanú totožné). Identity/verziu stráži
                # store.lookup; overrides/kotvy majú prednosť (kľúče overrides sa
                # NEROZPARSOVÁVAJÚ – id môže obsahovať '|'; podreťazcový test je
                # bezpečný, falošný zásah len spomalí).
                cid, rel = dec
                g = canon.get(cid)
                if g is not None and si not in used.get(id(g), set()) \
                        and _hard_veto(g, ev, time_tol) is None \
                        and (not ev.live or _score_ok(g, ev, rel) is not False):
                    _join(g, ev, rel)
                    if trace is not None:
                        trace[(ev.id, "cache")] = (cid, rel)
                    reg(g)
                    used.setdefault(id(g), set()).add(si)
                    continue
            if ev.live:
                # WP4.1: LIVE kandidáti cez BLOKY, ne all-against-all: skutočný začiatok -> 15-min
                # mriežka ±1; vymyslený (legacy) -> invertovaný index predpôn 4 znakov. Rozhoduje
                # len predvýber – vetá/okno/skóre platia ďalej, takže výsledok je rovnaký.
                if ev.start_real:
                    cands = [m for d in (-1, 0, 1) for m in index.get((ev.sport, True, _bucket(ev, 900) + d), [])]
                else:
                    # poradie podľa vzniku skupiny (ako v prematchi): poradie z množiny predpôn závisí
                    # od PYTHONHASHSEED a prvý vyhovujúci kandidát vyhráva -> výsledok sa menil po reštarte
                    cands = sorted(_live_pref_cands(index, pre, ev), key=lambda m: order[id(m)])
            else:
                # 1) bežné okno ±1 interval (rýchle); 2) až keď nič, zápasy s ROVNAKÝMI menami (po normalizácii)
                #    v širšom okne LOOSE_TIME – cez slovník mien, nie porovnávaním všetkého so všetkým
                b = _bucket(ev, size)
                if tier3:
                    cands = [m for d in (-1, 0, 1) for m in index.get((ev.sport, False, b + d), [])]
                else:
                    # len skupiny so spoločnou predponou: ostatné by brána nižšie aj tak preskočila bez
                    # vedľajšieho účinku, poradie (podľa vzniku) ostáva -> rovnaké skupiny aj trace
                    cands = list({id(m): m for d in (-1, 0, 1) for p in pre
                                  for m in pindex.get((ev.sport, b + d, p), ())}.values())
                cands.sort(key=lambda m: order[id(m)])
                nh, na = _normalize(ev.home, v2), _normalize(ev.away, v2)
                seen = set(map(id, cands))   # identita, nie dataclass __eq__ (O(polí) na porovnanie)
                cands += [m for m in names.get((ev.sport, nh, na), []) + names.get((ev.sport, na, nh), [])
                          if id(m) not in seen]
                if ev.sport in wide:           # tenis (v2 aj ďalšie): iné časy pri rovnakých (nie úplne rovnako písaných) menách
                    k = int(LOOSE_TIME[ev.sport].total_seconds() // size) + 1
                    seen = set(map(id, cands))
                    for d in range(-k, k + 1):
                        if abs(d) <= 1:
                            continue
                        if tier3:
                            more = index.get((ev.sport, False, b + d), [])
                        else:
                            more = sorted({id(m): m for p in pre for m in pindex.get((ev.sport, b + d, p), ())}.values(),
                                          key=lambda m: order[id(m)])
                        cands += [m for m in more if id(m) not in seen]
            target = None
            for m in cands:
                if si in used.setdefault(id(m), set()):   # dva zápasy jedného zdroja nie sú ten istý zápas
                    continue
                if not ev.live and pre.isdisjoint(gpre[id(m)]):
                    continue
                ovv = _ov_pair(ov, m.id, ev.id) if ov else None
                if ovv == "different":
                    # WP2.B2 vrstva 0: „different“ = tvrdý zákaz – nespája sa, hypotéza nesmie vzniknúť
                    if trace is not None:
                        trace[(min(m.id, ev.id), max(m.id, ev.id))] = ("veto", "override")
                    continue
                if ovv in ("same", "same_swapped") and _hard_veto(m, ev, time_tol) is None:
                    # vrstva 0: vynútená orientácia; tvrdé veto nesúhlasí -> padá do bodovania,
                    # dvojica sa rieši ako neistá (override_conflict, plán 8.1)
                    rel = "swapped" if ovv == "same_swapped" else "same"
                    if trace is not None:
                        trace[(min(m.id, ev.id), max(m.id, ev.id))] = ("override", ovv)
                    target = m
                    _join(target, ev, rel)
                    break
                if ovv in ("same", "same_swapped"):
                    # vynútené spojenie kontradvertuje tvrdé veto: neistá dvojica override_conflict
                    if trace is not None:
                        trace[(min(m.id, ev.id), max(m.id, ev.id))] = ("veto", "override_conflict")
                    continue
                if anchors is not None and (akey := (min(m.id, ev.id), max(m.id, ev.id))) in anchors:
                    dec = anchors[akey]
                    if dec["outcome"] != "match":       # sanity konflikt kotvy (anchor_conflict) → neistá dvojica
                        if trace is not None:
                            trace[akey] = ("veto", "anchor_conflict")
                        continue
                    rel = dec.get("rel")
                    if rel not in ("same", "swapped"):
                        # kotva určuje IDENTITU, nie poradie strán: bez orientácie z mien s maržou
                        # by kurzy mohli byť spojené prehodene (falošný surebet) -> ambiguous_orientation
                        if trace is not None:
                            trace[akey] = ("anchor", "unknown")
                        continue
                    if ev.live and _score_ok(m, ev, rel) is False:
                        if trace is not None:
                            trace[akey] = ("veto", "score_conflict")
                        continue                       # nález 1: aj kotva musí súhlasiť so stavom LIVE
                    if trace is not None:
                        trace[akey] = ("anchor", rel)
                    target = m
                    _join(target, ev, rel)
                    reg(target)
                    break
                if _tier3_on():
                    # §2 (WP2.C): skórované priradenie 1:1 nad odhodenými kandidátmi $
                    m3, rel3, d3 = _assigned_target(cands, ev, si, used, threshold, time_tol, v2, trace, ov)
                    if d3 is not None and m3 is None:
                        continue       # marža rozhodla nejasne: pár ide do hypotéz, nie do skupiny
                    if m3 is None:
                        break          # žiadny MATCH kandidát
                    rel = rel3
                    if trace is not None:
                        trace[(min(m3.id, ev.id), max(m3.id, ev.id))] = ("rel3", rel or "unknown")
                    target = m3
                    if ev.live and _score_ok(m3, ev, rel or "same") is False:
                        if trace is not None:
                            trace[(min(m3.id, ev.id), max(m3.id, ev.id))] = ("veto", "score_conflict")
                        target = None
                        continue           # nález 1: iné skóre v zvolenej orientácii (WP1.4)
                    if not rel or rel == "unknown":
                        continue       # MATCH s nejasnou orientáciou: provisional (plán 8.2)
                    _join(target, ev, rel)
                    reg(target)
                    break
                else:
                    rel, detail = _decide(m, ev, threshold, time_tol, v2)
                    if trace is not None:
                        trace[(min(m.id, ev.id), max(m.id, ev.id))] = detail
                    _shadow_tier3(m, ev, rel, threshold, time_tol, trace)   # WP2.0: rozdiel starej/novej vrstvy
                if ev.live and _score_ok(m, ev, rel or "same") is False:
                    # nález 1: skóre v zvolenej orientácii nesúhlasí – nespájať (WP1.4);
                    # do trace záznam konfliktu, aby pár NEOSTAL bez hypotézy (rel by znamenalo match)
                    if trace is not None:
                        trace[(min(m.id, ev.id), max(m.id, ev.id))] = ("veto", "score_conflict")
                    continue
                if not rel or rel == "unknown":
                    continue           # „unknown“ nie je orientácia (WP1.1); provisional rieši resolve (plán 8.2)
                target = m
                _join(target, ev, rel)
                reg(target)
                break
            if target is None:
                reg(_prom(ev, si, pre))
                continue
            used.setdefault(id(target), set()).add(si)
    return merged



def _live_pref_cands(index: dict, pre: frozenset, ev: Event) -> list:
    """WP4.1: LIVE bez skutočného začiatku (legacy zdroje) – kandidáti podľa predpôn
    mien (invertovaný index) + 15-min bloky okolo začiatku; bez spoločnej predpony
    mená podobné byť nemôžu (rovnaké rozumnenie ako prefixová brána cyklu –
    skupiny ostanú rovnaké ako pri plnom all-against-all predvýbere)."""
    out: dict[int, Event] = {}
    for p in pre:
        for m in index.get((ev.sport, True, "p", p), []):
            out[id(m)] = m
    for d in (-1, 0, 1):
        for m in index.get((ev.sport, True, _bucket(ev, 900) + d), []):
            out.setdefault(id(m), m)
    return [m for m in out.values() if not pre.isdisjoint(_prefixes(m.home, m.away, True))]


def _shadow_tier3(a: Event, b: Event, active_rel: str | None, threshold: float,
                  time_tol: timedelta, trace: dict | None) -> None:
    """WP2.0 tieň: keď vrstva 3 nerozhoduje aktívne (MATCH_TIER3=0), spočíta jej verdikt
    pre už porovnaný pár a ROZDIEL proti aktivnej ceste zapíše do trace ("shadow", ...) –
    resolve() ich prenesie do decisions (žiadny vplyv na párovanie ani hypotézy).
    trace=None (bežný merge_sources bez trace) alebo MATCH_TIER3_SHADOW=0: nič sa nepočíta
    (tieň stojí ~1/5 času resolve – v produkcii len na vyžiadanie, report: match_eval shadow)."""
    from . import config
    if _tier3_on() or trace is None or not getattr(config, "MATCH_TIER3_SHADOW", False):
        return
    d3 = _decide_tier3(a, b, threshold, time_tol, True)
    t3_rel = d3.get("rel") if d3["outcome"] == "match" else None
    active_match = bool(active_rel)
    if (d3["outcome"] == "match") != active_match or (active_match and t3_rel != active_rel):
        # dôvod páru v trace sa NESMIE prepísať – rozdiel ide pod vlastný kľúč
        trace[("shadow", min(a.id, b.id), max(a.id, b.id))] = \
            (d3["outcome"], t3_rel, active_rel)


def _assigned_target(cands: list, ev: Event, si: int, used: dict, threshold: float,
                     time_tol: timedelta, v2: bool, trace: dict | None,
                     ov: dict | None) -> tuple:
    """§2 (WP2.C): priradenie na dvojici stávkoviek 1:1 nad ODHODNOTENÝMI kandidátmi:
    skóre páru (tier 3: min/max dôkaz strán) zoradené ZOSTUPNE, rozhoduje najlepší pár.
    Marža vzájomného najlepšieho: pri skoro rovnakom skóre dvoch kandidátov žiadny
    nevyhráva (pár ide do hypotéz) – R10: nesprávna dvojica neprejde ani v jednom
    poradí zdrojov. Overrides "different" kandidáta rovno vyradí. Vracia (m, rel, d3)."""
    scored = []
    for m in cands:
        if si in used.setdefault(id(m), set()):
            continue
        if ov and _ov_pair(ov, m.id, ev.id) == "different":
            continue
        d3 = _decide_tier3(m, ev, threshold, time_tol, True)
        if trace is not None:
            key = (min(m.id, ev.id), max(m.id, ev.id))
            if d3.get("veto"):
                trace[key] = ("veto", d3["veto"])
            elif d3["outcome"] == "ambiguous":
                trace[key] = ("amb", "event")
        if d3["outcome"] != "match":
            continue
        lo, hi = d3.get("evidence", {}).get("grades", (0, 0))
        scored.append((lo * 10 + hi, min(m.id, ev.id), max(m.id, ev.id), m, d3))
    if not scored:
        return None, None, None
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    if len(scored) > 1 and scored[1][0] >= scored[0][0] - 1:
        # marža: druhý kandidát skoro rovnaký (min-dôkaz zhodný) -> neistota, nie potvrdenie
        return None, None, scored[0][4]
    m0, d30 = scored[0][3], scored[0][4]
    return m0, d30.get("rel"), d30

def _fixture_parts(ev: Event) -> tuple:
    """(stávkovka, fixture_id, fáza) z ID ('book:fix' – delí na POSLEDNEJ dvojbode)."""
    book, _, fid = str(ev.id).rpartition(":")
    return book, fid, "live" if ev.live else "prematch"


def _cached_joins(sources, store, v2: bool) -> dict:
    """Vrstva 2 (WP2.B1): mapá ev.id -> (canonical_event_id, orientácia) pre zápasy
    s nezmenenou identitou a verziou pravidiel. Rozhodnutie sa znovu použije IBA
    keď sa skupina ZNOVU SKOMPLETUJE CELÁ: každý člen kanonického ID minulého cyklu
    je v tomto skene s nezmenenou identitou. Chýbajúci/zmenený člen = celá skupina
    padá na čerstvý sken (inak by cache rozdieľovala skupiny, ktoré plán zakazuje).
    Chyba registra = prázdna mapá (fail closed, stateless ako bez registra)."""
    from .match_store import identity_hash
    out: dict[str, tuple] = {}
    try:
        hits: dict[str, tuple] = {}
        ev_key: dict[str, tuple] = {}
        for src in sources:
            for ev in src:
                book, fid, phase = _fixture_parts(ev)
                ev_key[ev.id] = (book, fid, phase)
                row = store.lookup(book, fid, phase, identity_hash(ev, v2))
                if row and row.get("status") == "match" \
                        and row.get("orientation") in ("same", "swapped") \
                        and row.get("canonical_event_id"):
                    hits[ev.id] = (row["canonical_event_id"], row["orientation"])
        if not hits:
            return {}
        by_canon = store.links_by_canonical()
        groups: dict[str, list[str]] = {}
        for ev_id, (cid, _rel) in hits.items():
            groups.setdefault(cid, []).append(ev_id)
        for cid, members in groups.items():
            expected = by_canon.get(cid)
            if not expected or len(members) < 2:
                continue                      # skupina v registri neexistuje / bola len 1
            if {ev_key[m] for m in members} != set(expected):
                continue                      # skupina sa zmenila: všetci čerstvo (bez stale joinov)
            for m in members:
                out[m] = hits[m]
        return out
    except Exception:  # noqa: BLE001 – register nesmie zhodiť párovanie
        return {}


def _store_cycle_writes(sources, resolution: Resolution, store, v2: bool,
                        prior: dict, anchors: dict | None, trace: dict | None = None) -> None:
    """Zápis cyklu do registra (WP2.B1/B3): linky write-behind (pamäť hneď, disk na
    pozadí), dôkazy pre učenie aliasov, naučené aliasy + ich perzistencia. Všetko
    v try/except – chyba registra nikdy nezastaví párovanie."""
    from .match_store import identity_hash
    try:
        member: dict[str, Event] = {}
        for g in resolution.confirmed:
            for mid in g.members or []:
                member[mid] = g
        prov: set[str] = set()
        for pg in resolution.provisional:
            prov.update(pg.members or [])
        hashes: dict[str, str] = {}
        items = []
        for src in sources:
            for ev in src:
                book, fid, phase = _fixture_parts(ev)
                h = hashes.setdefault(ev.id, identity_hash(ev, v2))
                g = member.get(ev.id)
                if g is not None and len(g.members or []) > 1:
                    status, orientation, canon = "match", (g.orient or {}).get(ev.id) or "unknown", g.canonical_id
                elif ev.id in prov:
                    status, orientation, canon = "ambiguous", "unknown", None
                else:
                    status, orientation, canon = "unmatched", "unknown", None
                items.append({"bookmaker": book, "fixture_id": fid, "phase": phase,
                              "identity_hash": h, "status": status, "orientation": orientation,
                              "canonical_event_id": canon,
                              "alias_ids": store.alias_ids(ev.sport, (_normalize(ev.home, True),
                                                                      _normalize(ev.away, True))),
                              "evidence": {"cached": bool(prior.get(ev.id))},
                              "start_ts": ev.start.timestamp()})
        if items:
            store.record_decisions(items)
        touched = _alias_evidence(sources, resolution, store, v2, anchors, trace)
        if touched:
            store.learn_alias_from_corrob(touched)
            store.persist_corrob()
    except Exception:  # noqa: BLE001
        pass


def _alias_evidence(sources, resolution: Resolution, store, v2: bool,
                    anchors: dict | None, trace: dict | None = None) -> set:
    """Dôkazy na učenie aliasov (WP2.B3): tier 1 kotvy a tier 3 MATCH (trace „rel3“),
    vždy dvojice z jednej potvrdenej skupiny s JEDNOZNAČNOU orientáciou. Vráti
    dotknuté kľúče koroborácie (sport, na, nb). AMBIGUOUS nikdy neučí – do tejto
    funkcie sa nedostane, pretože hypotézy nie sú potvrdené spojenia."""
    by_id: dict[str, Event] = {}
    for src in sources:
        for ev in src:
            by_id[ev.id] = ev
    member: dict[str, Event] = {}
    for g in resolution.confirmed:
        for mid in g.members or []:
            member[mid] = g
    want: set[tuple[str, str, int, str]] = set()
    # svedectvá z rozsudkov, ktoré merge naozaj použil (trace): tier 0 override operátora
    # (same/same_swapped), tier 1 kotva so známou orientáciou, tier 3 MATCH (len kandidát)
    for key, detail in (trace or {}).items():
        if not (isinstance(key, tuple) and len(key) == 2 and isinstance(detail, tuple)):
            continue
        kind, val = detail[0], detail[1] if len(detail) > 1 else None
        if kind == "override" and val in ("same", "same_swapped"):
            want.add((key[0], key[1], 0, "swapped" if val == "same_swapped" else "same"))
        elif kind == "anchor" and val in ("same", "swapped") \
                and (anchors or {}).get(key, {}).get("outcome") == "match":
            want.add((key[0], key[1], 1, val))
        elif kind == "rel3" and val in ("same", "swapped"):
            want.add((key[0], key[1], 3, val))
    touched = set()
    for aid, bid, tier, rel in sorted(want):
        a, b = by_id.get(aid), by_id.get(bid)
        if a is None or b is None or member.get(aid) is not member.get(bid):
            continue
        touched |= _note_pair_names(a, b, rel, sorted((aid, bid)), store, tier)
        if tier in (0, 1) and (a.competition_id or a.league) and (b.competition_id or b.league):
            touched.add(store.note_competition_evidence(a.sport, _comp_key(a), _comp_key(b),
                                                        "|".join(sorted((aid, bid))), tier))
    return touched


def _note_pair_names(a: Event, b: Event, rel: str | None, pair: list, store, tier: int) -> set:
    """Zapíše obe zarovnané dvojice mien do koroborácie (len DIFFERENTNÉ po normalizácii –
    zhodné učiť alias nemá zmysel). Vráti dotknuté kľúče."""
    out = set()
    if rel not in ("same", "swapped"):
        return out
    pairs = ((a.home, b.home), (a.away, b.away)) if rel == "same" \
        else ((a.home, b.away), (a.away, b.home))
    key = "|".join(pair)
    for x, y in pairs:
        nx, ny = _normalize(x, True), _normalize(y, True)
        if nx and ny and nx != ny and not store.alias_e4(a.sport, nx, ny, count=False):
            store.note_pair_evidence(a.sport, nx, ny, key, tier=tier)
            na_, nb_ = (nx, ny) if nx <= ny else (ny, nx)
            out.add((a.sport, na_, nb_))
    return out
def resolve(
    sources: list[list[Event]],
    threshold: float = 0.8,
    time_tol: timedelta = timedelta(minutes=15),
    v2: bool | None = None,
    overrides: dict | None = None,
    store=None,
) -> Resolution:
    """Párovanie s tromi výsledkami (D1/D2): potvrdené zápasy, neisté hypotézy, rozhodnutia o pároch.

    store (WP2.B1, vrstva 2): MatchStore zapnutý cez MATCH_STORE=1; None = stateless,
    správanie identické ako doteraz. Cachované rozhodnutia sa použijú len pri nezmenenej
    identite (hash) a verzii pravidiel, vrstvy 0/1 (override/kotvy) majú prednosť. Nové
    alebo zmenené zápasy idú cez kandidátsky sken. O konečných rozhodnutiap sa zapisuje
    write-behind do registra (pamäť hneď, disk na pozadí); aliasy účastníkov sa učia
    iba z kotiev (tier 1) a MATCH vrstvy 3 (WP2.B3).

    overrides (WP2.B2, vrstva 0): {"a|b": verdikt} s usporiadanými ID ('|'.join(sorted)).
    'different' = tvrdý zákaz (nič sa nespája, žiadna hypotéza), 'same'/'same_swapped'
    = vynútené spojenie s danou orientáciou, pokiaľ ho nevyvráti tvrdé veto (inak
    provizórna hypotéza s dôvodom override_conflict, plán 8.1)."""
    global _STORE
    _STORE = store
    v2 = True if _tier3_on() else _v2(v2)   # tier 3 je kalibrovaný na v2 slovníkoch („united“, zz-štáty, iniciály W.)
    trace: dict[tuple, tuple] = {}
    ov = _norm_overrides(overrides)
    if store is not None:
        # vrstva 0 má prednosť pred cache (plán 8.1): pair-overrides z registra
        # sa spoja s argumentom –MatchStore drží aj zrkadlo v stateless režime
        try:
            ov = {k: o.get("verdict") for (scope, k), o in store.active_overrides().items()
                  if scope == "pair" and o.get("verdict")} | ov
        except Exception:  # noqa: BLE001 – register nesmie zhodiť párovanie
            pass
    anchors = _anchor_decisions(sources)      # vrstva 1 (WP2.A): kotvy podľa menovaných ID
    prior = _cached_joins(sources, store, v2) if store is not None else {}
    resolution = Resolution(confirmed=merge_sources(sources, threshold, time_tol, v2,
                                                    trace, ov, anchors, prior))
    if _tier3_on():
        resolution.confirmed = _consistency_split(resolution.confirmed, resolution.decisions,
                                                  threshold, time_tol, True)
    resolution.provisional, resolution.decisions = _hypotheses(sources, threshold, time_tol, v2,
                                                               trace, resolution.confirmed, ov, anchors)
    if store is not None:
        _store_cycle_writes(sources, resolution, store, v2, prior, anchors, trace)
    return resolution


def _consistency_split(groups: list[Event], decisions: list[dict], threshold: float,
                      time_tol: timedelta, v2: bool) -> list[Event]:
    """§2 (WP2.C): konzistentné zhlukovanie – skupina nesmie obsahovať dvojicu, o ktorej
    tier 3 hovorí DISTINCT. Prechodné spojenie (a~b, b~c, a≁c) sa rozdelí NA SLABŠOM
    člene: pár s najnižším dôkazom vypadne, zvyšok ostáva; tí, čo vypadli, idú bokom
    a dvojice sa zapíšu do decisions ako ambiguous (k review, plán 8.5 split-audit).
    Nikdy nerozdelí skupinu s dvojmi členmi bez DISTINCT dôkazu."""
    out: list[Event] = []
    for g in groups:
        mem = getattr(g, "members", None) or [g.id]
        if len(mem) < 3:
            out.append(g)
            continue
        # zdrojové zápasy členov: kurzy nesú.bookmaker, id nesú members – pre pár treba
        # mená: použijeme orient_sig podpis strán člena (nález 2) uložený pri rozhodnutí
        sigs = getattr(g, "orient_sig", {}) or {}
        pairs_bad = []
        ids = list(mem)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                sa, sb = sigs.get(ids[i]), sigs.get(ids[j])
                if not sa or not sb:
                    continue
                ea = Event(ids[i], g.sport, g.league or "", sa[0], sa[1], g.start, live=g.live)
                eb = Event(ids[j], g.sport, g.league or "", sb[0], sb[1], g.start, live=g.live)
                if _decide_tier3(ea, eb, threshold, time_tol, v2)["outcome"] == "distinct":
                    pairs_bad.append((ids[i], ids[j]))
        if not pairs_bad:
            out.append(g)
            continue
        # rozdel na slabšom člene: člen s najviac DISTINCT pármi vypadáva; zvyšok skupiny
        # ostáva potvrdený (rozdielne dvojice v ňom už niesú), vypadnutý ide na review
        from collections import Counter as _C
        from dataclasses import replace as _replace
        counts = _C(x for pair in pairs_bad for x in pair)
        drop = max(counts, key=lambda k: (counts[k], k))
        book_drop = drop.split(":", 1)[0]
        kept = _replace(g)
        kept.members = [m for m in mem if m != drop]
        kept.canonical_id = canonical_event_id(kept.members) if len(kept.members) > 1 else None
        kept.orient = {k: v for k, v in (g.orient or {}).items() if k != drop}
        kept.orient_sig = {k: v for k, v in (getattr(g, "orient_sig", {}) or {}).items() if k != drop}
        kept.markets = {mk: {o: [q for q in qs if q.bookmaker != book_drop]
                             for o, qs in outs.items()}
                        for mk, outs in g.markets.items()}
        kept.markets = {mk: outs for mk, outs in kept.markets.items() if outs}
        if kept.members:
            out.append(kept)
        else:
            kept.markets = g.markets
            out.append(g)
        decisions.append({"a": drop, "b": ",".join(m for m in ids if m != drop),
                          "outcome": "ambiguous", "orientation": "unknown", "tier": 3,
                          "reasons": ["cluster_split"], "evidence": {"distinct_pairs": len(pairs_bad)}})
    return out


def _anchor_decisions(sources: list[list[Event]]) -> dict | None:
    """Vrstva 1 (WP2.A, D1): rozhodnutia z kotiev – zápasy rôznych stávkoviek so spoločným
    menovaným ID (Event.refs). Kotva rozhoduje IDENTITU; orientácia sa počíta zúčastníkmi
    s maržou (WP1.1). Sanity konflikt = ambiguous (žiadne MATCH), páry vracia anchors.py."""
    from . import anchors as _anchors
    flat = [e for src in sources for e in src]
    if not any(ev.refs for ev in flat):
        return None                            # žiadne kotvy: nič na rozhodovanie (rýchla cesta)
    out: dict[tuple, dict] = {}
    for anc in _anchors.anchor_pairs(flat):
        key = (min(anc.a.id, anc.b.id), max(anc.a.id, anc.b.id))
        rel = anc.orientation if anc.orientation in ("same", "swapped") else "unknown"
        out[key] = {"outcome": anc.outcome, "rel": rel, "reason": anc.reason}
    return out or None


def _norm_overrides(overrides: dict | None) -> dict:
    """{"join-kľúč páru": verdikt}; kľúč tvorí review.pair_key ('|'.join(sorted(ids))).
    ID samy môžu obsahovať '|', kľúč sa preto NIKDY nerozparsovaný – porovnáva sa celý."""
    return {str(k): v for k, v in (overrides or {}).items()
            if v in ("same", "same_swapped", "different")}


def _ov_pair(ov: dict, ida: str, idb: str) -> str | None:
    """Verdikt páru: kľúč '|'.join(sorted((ida, idb))) presne ako review.pair_key."""
    return ov.get("|".join(sorted((ida, idb))))


def _confirmed_groups(merged: list[Event]) -> dict[str, list[int]]:
    """Člen -> indexy potvrdených skupín (plán 8.2): pár v jednej skupine nie je hypotéza
    ani sa čerstvo nevyhodnocuje. Mapa je O(členov), nie O(členov²) frozensetov páru."""
    out: dict[str, list[int]] = {}
    for gi, e in enumerate(merged):
        if len(e.members) > 1:
            for mid in e.members:
                out.setdefault(mid, []).append(gi)
    return out


def _hypotheses(sources: list[list[Event]], threshold: float, time_tol: timedelta,
                v2: bool, trace: dict, merged: list[Event], ov: dict | None = None,
                anchors: dict | None = None) -> tuple:
    """Nález 6/10: hypotézy z BLOKOVANÝCH kandidátov merge_sources (rovnaký index, žiadne
    all-pairs), každý neusporiadaný pár jedenkrát, zoradené podľa dôkazov s deterministickým
    rozuzlením rovnosti, strop k=3 sa počíta OBOJM členom. Výsledok nezávisí od poradia
    zdrojov. Rozhodnutie (veto/relácia) sa preberá z trace – neprepočítava sa."""
    return _hyp_select(_hyp_scored(sources, threshold, time_tol, v2, trace, merged, ov), trace)


def _hyp_scored(sources: list[list[Event]], threshold: float, time_tol: timedelta,
                v2: bool, trace: dict, merged: list[Event], ov: dict | None = None) -> list[tuple]:
    """Fáza 1 hypotéz: (dôkaz, ida, idb, a, b, dôvod) pre každý neistý pár – závisí len od
    identity zápasov (nie od kurzov), preto ju incremental.MatchMemo smie znovu použiť."""
    v2 = _v2(v2)
    wide = V2_WIDE_SCAN if v2 else WIDE_SCAN
    size = max(60, int(time_tol.total_seconds()))
    index: dict[tuple, list[Event]] = {}
    pindex: dict[tuple, list[Event]] = {}   # (šport, live, blok, predpona) -> zápasy
    names: dict[tuple, list[Event]] = {}
    pairs: dict[tuple[str, str], tuple[Event, Event]] = {}   # usporiadaný pár id -> (a, b)
    confirmed = _confirmed_groups(merged)
    meta: dict[int, tuple] = {}     # id(zápasu) -> (zdroj, jeho potvrdené skupiny), raz na zápas

    def block(sport: str, live: bool, b: int, pre: frozenset):
        # prefixová brána cez invertovaný index (100 kníh = tisíce zápasov v bloku); poradie ani
        # duplicity nevadia: pár sa ukladá pod usporiadanými id a (nižšie id, vyššie id)
        if len(pre) == 1:
            return pindex.get((sport, live, b, next(iter(pre))), ())
        return {id(m): m for p in pre for m in pindex.get((sport, live, b, p), ())}.values()

    for si, events in enumerate(sources):
        for ev in events:
            pre = _prefixes(ev.home, ev.away, v2)
            if ev.live:
                # WP4.1: rovnaké LIVE bloky ako merge_sources (15-min mriežka / predpony legacy) –
                # pár mimo bloku by merge nikdy nespojil, hypotéza nad ním je len šum a O(n²)
                if ev.start_real:
                    cands = [m for d in (-1, 0, 1) for m in block(ev.sport, True, _bucket(ev, 900) + d, pre)]
                else:
                    cands = [m for m in _live_pref_cands(index, pre, ev)
                             if not pre.isdisjoint(_prefixes(m.home, m.away, v2))]
            else:
                b = _bucket(ev, size)
                cands = [m for d in (-1, 0, 1) for m in block(ev.sport, False, b + d, pre)]
                seen = set(map(id, cands))
                nh, na = _normalize(ev.home, v2), _normalize(ev.away, v2)
                for m in names.get((ev.sport, nh, na), []) + names.get((ev.sport, na, nh), []):
                    if id(m) not in seen and not pre.isdisjoint(_prefixes(m.home, m.away, v2)):
                        seen.add(id(m))
                        cands.append(m)
                if ev.sport in wide:
                    k = int(LOOSE_TIME[ev.sport].total_seconds() // size) + 1
                    cands += [m for d in range(-k, k + 1) if abs(d) > 1
                              for m in block(ev.sport, False, b + d, pre) if id(m) not in seen]
                # prefixová brána platí v oboch fázach: bez jedného spoločného začiatku slova
                # mená podobné byť nemôžu – LIVE all-pairs by bolo kvadratické (nález 6)
            src, ga = ev.id.rsplit(":", 1)[0], confirmed.get(ev.id)
            for m in cands:
                msrc, gb = meta[id(m)]
                if msrc == src:
                    continue       # dva zápasy jedného zdroja nie sú jedna hypotéza
                if ga is not None and gb is not None and any(g in gb for g in ga):
                    continue       # potvrdený pár v skupine nie je hypotéza (plán 8.2, nález 6: bez prepočtu)
                pairs.setdefault((min(ev.id, m.id), max(ev.id, m.id)), (m if m.id < ev.id else ev,
                                                                       ev if m.id < ev.id else m))
            meta[id(ev)] = (src, ga)
            bk = _bucket(ev, 900) if ev.live else _bucket(ev, size)
            if ev.live:     # bloky aj predpony LIVE číta _live_pref_cands (legacy bez začiatku)
                index.setdefault((ev.sport, True, bk), []).append(ev)
                if not ev.start_real:
                    for p in pre:
                        index.setdefault((ev.sport, True, "p", p), []).append(ev)
            else:
                names.setdefault((ev.sport, _normalize(ev.home, v2), _normalize(ev.away, v2)), []).append(ev)
            for p in pre:
                pindex.setdefault((ev.sport, ev.live, bk, p), []).append(ev)
    scored = []
    # Čerstvý dôvod závisí len od polí v _reason_sig (100 kníh = 100×100 párov dvoch susedných skupín,
    # mená/časy sa medzi knihami opakujú) – memo len počas tohto volania (aliasy sa medzitým nemenia)
    sigs: dict[int, int] = {}       # id(zápasu) -> číslo podpisu
    sig_no: dict[tuple, int] = {}
    fresh: dict[tuple[int, int], str | None] = {}

    def sig(e: Event) -> int:
        n = sigs.get(id(e))
        if n is None:
            n = sigs[id(e)] = sig_no.setdefault(_reason_sig(e), len(sig_no))
        return n

    # poradie párov výsledok nemení: scored sa nakoniec radí podľa (dôkaz, ida, idb) a id páru sú jedinečné
    for (ida, idb), (a, b) in pairs.items():
        ovv = _ov_pair(ov, ida, idb) if ov else None
        if ovv == "different":
            continue       # vrstva 0: zákaz revízora – žiadna hypotéza
        detail = trace.get((ida, idb))
        if detail is not None and detail[0] == "override":
            continue       # vrstva 0 „same“: už potvrdené override-spojenie – nie hypotéza
        if detail is not None and detail == ("veto", "anchor_conflict"):
            reason = "override_conflict" if ovv in ("same", "same_swapped") else "anchor_conflict"
            scored.append((_pair_evidence(a, b, reason, v2), ida, idb, a, b, reason))
            continue          # kotva so sanity konfliktom: neistá dvojica, hypotéza na revíziu (WP2.A)
        if detail is None:
            key = (sig(a), sig(b))
            reason = fresh[key] if key in fresh else \
                fresh.setdefault(key, _ambiguity_reason(a, b, threshold, time_tol, v2))
        else:
            reason = _reason_from_detail(detail, a, b, threshold, time_tol, v2)
        if reason is None and ovv in ("same", "same_swapped") and detail is not None:
            # vrstva 0 žiada verdikt „same“, ale tvrdé veto nesúhlasí (plán 8.1):
            # nespája sa a nesmie zmiznúť – hypotéza override_conflict na revíziu
            reason = "override_conflict"
        if reason is None:
            continue
        if ovv in ("same", "same_swapped") and reason != "ambiguous_event":
            reason = "override_conflict"   # plán 8.1: veto nesúhlasí s verdiktom -> neistá, viditeľná
        scored.append((_pair_evidence(a, b, reason, v2), ida, idb, a, b, reason))
    return scored


def _hyp_select(scored: list[tuple], trace: dict) -> tuple:
    """Fáza 2 hypotéz: poradie podľa dôkazu, strop MAX_HYPOTHESES na zápas, provizórne skupiny
    z AKTUÁLNYCH kurzov (zoznam `scored` sa radí na mieste)."""
    provisional: list[ProvisionalGroup] = []
    decisions: list[dict] = []
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    cap: dict[str, int] = {}
    for evscore, ida, idb, a, b, reason in scored:
        if cap.get(ida, 0) >= MAX_HYPOTHESES or cap.get(idb, 0) >= MAX_HYPOTHESES:
            decisions.append({"a": ida, "b": idb, "outcome": "ambiguous", "orientation": "unknown",
                              "tier": "score", "reasons": [reason], "evidence": {"excess": True}})
            continue
        pg = _provisional_pair(a, b, reason, reason != "ambiguous_event")
        if pg is None:
            # dvojica JE neistá, len nemá trhy na výpočet (napr. len trhy so stranami pri
            # ambiguous_orientation): skupina nevznikne, ale dôvod nesmie padnúť ticho (D2)
            decisions.append({"a": ida, "b": idb, "outcome": "ambiguous", "orientation": "unknown",
                              "tier": "score", "reasons": [reason], "evidence": {"no_markets": True}})
            cap[ida] = cap.get(ida, 0) + 1
            cap[idb] = cap.get(idb, 0) + 1
            continue
        provisional.append(pg)
        cap[ida] = cap.get(ida, 0) + 1
        cap[idb] = cap.get(idb, 0) + 1
    for k, detail in trace.items():          # WP2.0: rozdiely tieňa vrstvy 3 idú do decisions
        if not (isinstance(k, tuple) and len(k) == 3 and k[0] == "shadow"):
            continue                          # bežné dvojice (ida, idb) tu nepatria
        t3_out, t3_rel, active = detail
        decisions.append({"a": k[1], "b": k[2], "outcome": f"shadow_tier3_{t3_out}",
                          "orientation": t3_rel or "unknown", "tier": 3,
                          "reasons": ["shadow_diff"], "evidence": {"active": active or None}})
    return provisional, decisions


@lru_cache(maxsize=50_000)
def _league_class(league: str) -> "_identity.SquadClass":
    return _identity.squad_class_from_text(_identity.strip_division(league))


def _reason_sig(e: Event) -> tuple:
    """Všetko, čo _ambiguity_reason (→ _decide/_hard_veto/_names_relation/_plausible/_score_ok) zo zápasu
    číta; súťaž len cez krajiny a triedu (_squad_fields, _league_countries). Nové čítané pole = pridať sem."""
    return (e.sport, e.live, e.start, e.start_real, e.home, e.away, e.score,
            _league_countries(e.league), _league_class(e.league))


def _reason_from_detail(detail: tuple | None, a: Event, b: Event, threshold: float,
                        time_tol: timedelta, v2: bool) -> str | None:
    """Dôvod hypotézy z rozsudku páru: z trace (merge už rozhodol) alebo čerstvý pre pár,
    ktorý merge nevidel (zlomil sa skôr na prvom spojení). Zjednotene: potvrdený pár
    (same/swapped) nie je hypotéza; 'unknown' = ambiguous_orientation; veto gender = event;
    LIVE konflikt skóre pri plauzibilných menách = ambiguous_event (WP1.4, nález 1)."""
    if detail is None:
        return _ambiguity_reason(a, b, threshold, time_tol, v2)
    if detail[0] == "shadow":
        # WP2.0 tieň vrstvy 3: 5-tica v trace NIE JE rozsudok páru – prenesie sa do
        # decisions, tu sa hypotézou nestane (pár už má svoj skutočný detail inde/nikde)
        return None
    kind, val = detail
    if kind == "amb":
        return "ambiguous_event"           # tier 3: dôkazy v pásme – identita neistá (WP2.C, plán 6.C)
    if kind == "veto":
        if val == "score_conflict":
            # nález 1: identita sedela (rel aj mená), rozdielny je len LIVE stav – obe strany
            # ostanú a pár ide do hypotézy ambiguous_event (WP1.4), nie do zabudnutia
            return "ambiguous_event" if _plausible(a, b, threshold, _squad(a)[0], v2) else None
        if val == "gender_ambiguous":
            # ženy bez značky: hypotéza len keď by mená inak sedeli (nie zdieľaný token „1905“);
            # v2 normalizácia vie vynechať „Women/ž.“ na jednej strane
            return "ambiguous_event" if _names_relation(a, b, threshold, time_tol, True) else None
        return "ambiguous_event" if val == "anchor_conflict" else None
    if val == "unknown":
        if a.live:
            same_ok = _score_ok(a, b, "same") is False and _normalize(a.home, v2) == _normalize(b.home, v2) \
                and _normalize(a.away, v2) == _normalize(b.away, v2)
            swapped_ok = _score_ok(a, b, "swapped") is False and _normalize(a.home, v2) == _normalize(b.away, v2) \
                and _normalize(a.away, v2) == _normalize(b.home, v2)
            if (same_ok or swapped_ok) and _plausible(a, b, threshold, _squad(a)[0], v2):
                return "ambiguous_event"   # WP1.4/nález 1: mená jednoznačné, rozdiel je len v stave zápasu
        return "ambiguous_orientation"
    if val is None:
        if a.live and _score_ok(a, b, "same") is False and _plausible(a, b, threshold, _squad(a)[0], v2):
            return "ambiguous_event"   # WP1.4: identita možná, len stávkovky nesúhlasia so stavom
        return None
    return None                          # same/swapped = potvrdené spojenie, žiadna hypotéza


def _pair_evidence(a: Event, b: Event, reason: str, v2: bool) -> float:
    """Silá dôkazu hypotézy (nález 10): lepšie páry (podobnejšie mená) majú prednosť."""
    kind = _squad(a)[0]
    return max(_pair_score(a.home, b.home, kind, v2, True), _pair_score(a.home, b.away, kind, v2, True)) \
        + max(_pair_score(a.away, b.away, kind, v2, True), _pair_score(a.away, b.home, kind, v2, True))


def _ambiguity_reason(a: Event, b: Event, threshold: float, time_tol: timedelta, v2: bool) -> str | None:
    """Čerstvý dôvod neistoty páru, ktorý merge nevidel (nález 6: zlomil sa skôr).
    VŽDY staré pravidlá, aj pod tier 3: čerstné rozhodnutie mimo skenu musí byť
    NEZÁVISLÉ od poradia zdrojov – marža 1:1 priradenia vrstvy 3 závisí od
    poradia kandidátov, čo by rozbilo nález 10 (F10). WP2.B1: pár cachovaných
    zápasov nemá trace detail; dôvod sa tu počíta totožne v cache aj bezcache behu."""
    rel, detail = _decide(a, b, threshold, time_tol, v2)
    if detail[0] == "veto":
        return "ambiguous_event" if detail[1] == "gender_ambiguous" \
            and _names_relation(a, b, threshold, time_tol, True) else None
    val = detail[1]
    if val == "unknown":
        return "ambiguous_orientation"
    if val is None:
        if a.live and _score_ok(a, b, "same") is False and _plausible(a, b, threshold, _squad(a)[0], v2):
            return "ambiguous_event"   # WP1.4: identita možná, ale stávkovky nesúhlasia so stavom
        return None
    return None                          # same/swapped = potvrdené spojenie, žiadna hypotéza


def _provisional_pair(a: Event, b: Event, reason: str, orientation_free: bool) -> ProvisionalGroup | None:
    """Kópia zlúčenia dvoch zápasov; pri orientation_free len trhy bez strán (WP1.1) –
    filtrej sa OBE strany, inak by trhy so stranami prešli cez kópiu prvého zápasu."""
    ev = _copy(a)
    ev.members = sorted({a.id, b.id})
    ev.canonical_id = None
    if orientation_free:
        ev.markets = {m: outs for m, outs in ev.markets.items() if side_free(m)}
    for market, outcomes in b.markets.items():
        if orientation_free and not side_free(market):
            continue
        for outcome, quotes in outcomes.items():
            for q in quotes:
                ev.add_quote(market, outcome, q)
    if not ev.markets:
        return None
    return ProvisionalGroup(event=ev, reasons=[reason], members=sorted([a.id, b.id]), orientation_free=orientation_free)


def _esport_title(ev: Event) -> str | None:
    if ev.live:
        return ev.esport_game or _identity.esport_game(ev.league)
    return _identity.esport_game(ev.league, {"esport_game": ev.esport_game})


def _titles_compatible(titles) -> bool:
    # Neznáma hra zakladateľa nesmie skryť rozpor dvoch ďalších členov.
    return len({title for title in titles if title}) <= 1


@dataclass(slots=True)
class EventIdentityProof:
    """Natívne hlavičky a ich podpisy v čase rozhodnutia, nie verdikt legacy resolvera."""
    native: dict[str, Event]
    signatures: dict[str, _identity.FixtureEvidence]
    instance: str
    contexts: tuple
    anchor_bridge: bool = False
    anchor_dt_sec: float = 0.0
    fixture_scoped: bool = False
    _sig_key: tuple | None = None
    # FixtureEvidence neobsahuje hru. Pri obnove kurzov sa cez replace() mení aj
    # native, preto tvrdenie každého člena viažeme na okamih rozhodnutia.
    esport_titles: frozenset[tuple[str, str | None]] | None = None

    def __post_init__(self) -> None:
        if self.esport_titles is None and self.native:
            first = next(iter(self.native.values()))
            if first.sport == "esports" and not first.live:
                self.esport_titles = frozenset((mid, _esport_title(ev)) for mid, ev in self.native.items())


def _verified_orientation(a, b) -> str | None:
    if a.instance != b.instance:
        return None
    if a.sides == b.sides:
        return "same"
    if a.sides == b.sides[::-1]:
        return "swapped"
    return None


def _anchor_bridge_orientation(ev_a: Event, sig_a: _identity.FixtureEvidence,
                               ev_b: Event, sig_b: _identity.FixtureEvidence,
                               *, max_dt: float = 900.0) -> tuple[str | None, int, int, float]:
    """Orientácia a sila mennej koroborácie pri spoločnej auditovanej externej kotve (P2).

    Vráti `(orientation, min_side_score, margin, dt_sec)`.
    Pravidlá:
    - Rovnaký šport, fáza (live), zlučiteľná súťažná trieda (prísne), zlučiteľný esports titul,
      žiadny rozpor v overených `mapped` účastníkoch, krajinách ani referenciách.
    - Orientácia musí byť jednoznačná (marža alebo presná zhoda zamapovaných strán); symetrické mená
      bez marže nikdy nehádajú orientáciu (`orientation=None`).
    """
    if sig_a.instance[:2] != sig_b.instance[:2]:
        return None, 0, 0, math.inf
    dt = abs(sig_a.instance[2] - sig_b.instance[2])
    if dt > max_dt:
        return None, 0, 0, dt
    if ev_a.sport == "esports":
        ga, gb = _esport_title(ev_a), _esport_title(ev_b)
        if ga and gb and ga != gb:
            return None, 0, 0, dt
    ac, bc = _league_countries(ev_a.league), _league_countries(ev_b.league)
    if ac and bc and ac.isdisjoint(bc):
        return None, 0, 0, dt
    if sig_a.competition and sig_b.competition and sig_a.competition != sig_b.competition:
        return None, 0, 0, dt
    rb = dict(sig_b.refs)
    if any(rb.get(ns, val) != val for ns, val in sig_a.refs):
        return None, 0, 0, dt
    kind_a, ha_cls, aa_cls = _identity.participant_class(ev_a.home, ev_a.away, ev_a.sport, ev_a.league or "")
    kind_b, hb_cls, ab_cls = _identity.participant_class(ev_b.home, ev_b.away, ev_b.sport, ev_b.league or "")
    if kind_a != kind_b:
        return None, 0, 0, dt
    if ev_a.sport in {"tennis", "tabletennis", "table-tennis", "badminton"}:
        ha_cls = _identity.SquadClass(ha_cls.gender, ha_cls.age, ha_cls.reserve if ha_cls.reserve != "b" else _identity.UNKNOWN)
        aa_cls = _identity.SquadClass(aa_cls.gender, aa_cls.age, aa_cls.reserve if aa_cls.reserve != "b" else _identity.UNKNOWN)
        hb_cls = _identity.SquadClass(hb_cls.gender, hb_cls.age, hb_cls.reserve if hb_cls.reserve != "b" else _identity.UNKNOWN)
        ab_cls = _identity.SquadClass(ab_cls.gender, ab_cls.age, ab_cls.reserve if ab_cls.reserve != "b" else _identity.UNKNOWN)

    def _side_match(side_l, side_r, name_l, name_r, cls_l, cls_r) -> tuple[bool, int]:
        if not _identity.squad_strict_compatible(cls_l, cls_r, kind=kind_a):
            return False, 0
        if side_l[0] == side_r[0] == "mapped":
            return (True, 100) if side_l == side_r else (False, 0)
        if side_l[0] == "pair" or side_r[0] == "pair":
            if side_l[0] != side_r[0]:
                return False, 0
            if side_l == side_r:
                return True, 100
            # Ak sú obaja hráči v dvojici zamapovaní na iné kanonické ID, je to konflikt
            if all(p[0] == "mapped" for p in side_l[1:]) and all(p[0] == "mapped" for p in side_r[1:]):
                return False, 0
        sc, _, _ = lexical_pair_score(name_l, name_r, kind=kind_a, squad_a=cls_l, squad_b=cls_r)
        return True, sc

    ok_s0, sc_s0 = _side_match(sig_a.sides[0][0], sig_b.sides[0][0], ev_a.home, ev_b.home, ha_cls, hb_cls)
    ok_s1, sc_s1 = _side_match(sig_a.sides[1][0], sig_b.sides[1][0], ev_a.away, ev_b.away, aa_cls, ab_cls)
    ok_w0, sc_w0 = _side_match(sig_a.sides[0][0], sig_b.sides[1][0], ev_a.home, ev_b.away, ha_cls, ab_cls)
    ok_w1, sc_w1 = _side_match(sig_a.sides[1][0], sig_b.sides[0][0], ev_a.away, ev_b.home, aa_cls, hb_cls)

    same_ok = ok_s0 and ok_s1 and (not ev_a.live or _score_ok(ev_a, ev_b, "same") is not False)
    swap_ok = ok_w0 and ok_w1 and (not ev_a.live or _score_ok(ev_a, ev_b, "swapped") is not False)
    same_sum = (sc_s0 + sc_s1) if same_ok else -1
    swap_sum = (sc_w0 + sc_w1) if swap_ok else -1
    if same_sum < 0 and swap_sum < 0:
        return None, 0, 0, dt
    if same_sum > swap_sum and same_ok:
        margin = same_sum - max(0, swap_sum)
        # Pri spoločnej kotve vyžadujeme aspoň jednu koroborovanú stranu (nie úplne odlišné tímy Telford vs Oxford)
        if max(sc_s0, sc_s1) < 60 or margin < 25:
            return None, min(sc_s0, sc_s1), margin, dt
        return "same", min(sc_s0, sc_s1), margin, dt
    if swap_sum > same_sum and swap_ok:
        margin = swap_sum - max(0, same_sum)
        if max(sc_w0, sc_w1) < 60 or margin < 25:
            return None, min(sc_w0, sc_w1), margin, dt
        return "swapped", min(sc_w0, sc_w1), margin, dt
    return None, 0, 0, dt

def verified_orientation(event: Event, native: Event, evidence) -> str | None:
    fx = bool(getattr(event.identity_proof, "fixture_scoped", False))
    a = _identity.fixture_evidence(event, evidence, fixture_proof=fx)
    b = _identity.fixture_evidence(native, evidence, fixture_proof=fx)
    if a is None or b is None:
        return None
    if fx and (not _identity.fixture_proof_lineage(a)
               or _identity.fixture_proof_lineage(a) != _identity.fixture_proof_lineage(b)):
        return None
    rel = _verified_orientation(a, b)
    if rel is not None or fx:
        return rel
    proof = event.identity_proof
    if isinstance(proof, EventIdentityProof) and proof.anchor_bridge:
        if native.id not in proof.native:
            return None
        if not (set(a.anchors) & set(b.anchors) & set(proof.contexts)):
            return None
        rel_ab, min_sc, _margin, dt = _anchor_bridge_orientation(event, a, native, b, max_dt=900.0)
        if rel_ab is None or (dt > 120.0 and min_sc < 75):
            return None
        if event.orient.get(native.id) != rel_ab:
            return None
        return rel_ab
    return None

def _identity_claims_compatible(items) -> bool:
    refs, competitions, scores, games = {}, set(), set(), set()
    countries = None
    first, signature = items[0]
    for ev, sig in items:
        rel = _verified_orientation(signature, sig)
        if rel is None:
            return False
        if ev.sport == "esports":
            g = _esport_title(ev)
            if g:
                games.add(g)
                if len(games) > 1:
                    return False
        known = _league_countries(ev.league)
        if known:
            countries = known if countries is None else countries & known
            if not countries:
                return False
        if sig.competition is not None:
            competitions.add(sig.competition)
        for ns, ref in sig.refs:
            if refs.setdefault(ns, ref) != ref:
                return False
        if first.live:
            score = _norm_score(ev.score)
            if score is not None:
                # Otočiť natívne skóre do poradia zakladateľa, nie menový fuzzy odhad.
                scores.add(score if rel == "same" else score[::-1])
    return len(competitions) <= 1 and len(scores) <= 1

def _cohort_evidence(items: list[tuple[Event, _identity.FixtureEvidence]]) -> tuple:
    """Spoločný dôkaz musia mať všetci členovia, ktorí dôkaz prinášajú. Člen bez
    dôkazu (prázdne contexts) sa NIKDY neautorizuje, ale jeho tvrdenia sa stále
    kontrolujú: scope, refs, súťaž, krajina, skóre a konkurencia tej istej knihy ho
    nesmú vynechať ako skrytý konflikt. Dôkazový člen mimo prieniku blokuje."""
    if not items:
        return ()
    if len({sig.scope[0].lower() for _, sig in items}) != len(items) or not _identity_claims_compatible(items):
        return ()
    proven = [sig.contexts for _, sig in items if sig.contexts]
    if not proven:
        return ()
    return tuple(sorted(frozenset.intersection(*proven)))


def _instance_id(signature: _identity.FixtureEvidence) -> str:
    # Rovnaký čas a účastníci sú jeden blok; konkurenčné skupiny v bloku nepotvrdzujeme.
    return canonical_event_id([repr(signature.instance)]).replace("ev:", "verified-event:", 1)


def _fx_approved_members(evidence, lineage: tuple[str, str]):
    active = getattr(evidence, "fixture_active_members", None)
    if active is not None:
        return active.get(lineage)
    return evidence.fixture_members.get(lineage)


def _fixture_scoped_group_ok(items, proof, evidence) -> bool:
    """Fx skupina: aspoň 2 členovia vrátane TipsportSK (s oboma participant_ids),
    každý člen s aktívnym fx záznamom tej istej schválenej dávky (file, proposal),
    tvoriaci podmnožinu aktívnych schválených členov tejto dávky."""
    if len(items) < 2:
        return False
    if not any(sig.scope == ("TipsportSK", "prematch-cdp") and ev.participant_ids
               and len(ev.participant_ids) == 2 and all(ev.participant_ids)
               for ev, sig in items):
        return False
    lineages = set()
    for _ev, sig in items:
        if not any(str(r.native).startswith(_identity.FIXTURE_PROOF_PREFIX) for r in sig.records):
            return False
        lineage = _identity.fixture_proof_lineage(sig)
        if lineage is None:
            return False
        lineages.add(lineage)
    if len(lineages) != 1:
        return False
    approved = _fx_approved_members(evidence, lineages.pop())
    return bool(approved and proof.native.keys() <= approved)


def _fx_is_rotated_legacy_eviction_allowed(
    evicted_items: list[tuple[Event, _identity.FixtureEvidence]],
    outsider_ids: set[str],
    absent_approved_books: set[str],
) -> bool:
    """Demócia člena zo staršej legacy skupiny pri fx upgrade je povolená LEN vtedy,
    keď každý vyradený člen je zrotované/nové ID aktívne schválenej chýbajúcej
    stávkovky z tej istej fx dávky a nestojí na trvalých participant/competition väzbách."""
    if not evicted_items:
        return True
    for ev, sig in evicted_items:
        if ev.id not in outsider_ids:
            return False
        if sig.scope[0].lower() not in absent_approved_books:
            return False
        if any(r.kind in ("participant", "participant_id", "competition") for r in sig.records):
            return False
    return True


def _fx_anchor_outsiders_safe(
    proof_items: list[tuple[Event, _identity.FixtureEvidence]],
    proof_legacy_sigs: dict[str, _identity.FixtureEvidence | None],
    outsider_items: list[tuple[Event, _identity.FixtureEvidence]],
    evidence,
    distinct,
    *,
    spelling: bool = True,
) -> bool:
    """Prísna kontrola neoverených/zrotovaných peerov zdieľajúcich externú kotvu s fx skupinou.

    Vráti True len ak každý outsider patrí k odlišnej stávkovke, nie je schváleným fx ID
    (ktoré by malo driftovanú/revokovanú hlavičku), má presne zhodný (šport, live, výkop),
    zlučiteľné tvrdenia (súťaž, refs, krajiny, esport titul, squad class, zamapovaní účastníci),
    neodporuje žiadnemu denialu a spĺňa `_spelling_only` + prekryv slov voči natívnym menám."""
    if not outsider_items:
        return True
    if not spelling:
        return False
    mids = [ev.id for ev, _ in proof_items]
    out_ids = [ev.id for ev, _ in outsider_items]
    if _denied_members(sorted(mids + out_ids), distinct):
        return False
    all_books = [sig.scope[0].lower() for _, sig in proof_items] + [
        sig.scope[0].lower() for _, sig in outsider_items
    ]
    if len(set(all_books)) != len(all_books):
        return False

    first_sig = proof_items[0][1]
    inst_prefix = first_sig.instance[:3]
    canon_sides = {side[0][1] for side in first_sig.sides if side[0][0] == "mapped"}
    canon_comp = first_sig.competition
    s_shape = tuple(sorted((side[0] == "pair", cls) for side, cls in first_sig.sides))
    # Aj pri neznámej krajine/hre celej fx skupiny si musia rozumieť outsideri
    # navzájom. Pri viacvýznamových názvoch musí ostať spoločná možnosť pre všetkých.
    refs: dict[str, str] = {}
    countries = None
    games: set[str] = set()
    for ev, sig in chain(proof_items, outsider_items):
        for ns, val in sig.refs:
            if refs.setdefault(ns, val) != val:
                return False
        known = _league_countries(ev.league)
        if known:
            countries = known if countries is None else countries & known
            if not countries:
                return False
        if ev.sport == "esports":
            g = _esport_title(ev)
            if g:
                games.add(g)
                if len(games) > 1:
                    return False

    def _raw_words(ev: Event) -> set[str]:
        text = _identity.exact_name(ev.home) + " " + _identity.exact_name(ev.away)
        return set(re.findall(r"[^\W_]{3,}", text)) or set(re.findall(r"[^\W_]+", text))

    fx_ids = getattr(evidence, "fixture_ids", ())
    for u_ev, u_sig in outsider_items:
        if u_ev.id in fx_ids:
            return False
        if u_sig.instance[:3] != inst_prefix:
            return False
        if u_sig.competition is not None and canon_comp is not None and u_sig.competition != canon_comp:
            return False
        u_shape = tuple(sorted((side[0] == "pair", cls) for side, cls in u_sig.sides))
        if u_shape != s_shape:
            return False
        u_mapped = {side[0][1] for side in u_sig.sides if side[0][0] == "mapped"}
        if u_mapped and not (u_mapped <= canon_sides):
            return False

    shared_refs = {ref for _, sig in proof_items for ref in sig.anchors} & {
        ref for _, u_sig in outsider_items for ref in u_sig.anchors
    }
    if not shared_refs:
        return False
    for ref in shared_refs:
        s_peers = [(ev, sig) for ev, sig in proof_items if ref in sig.anchors]
        u_peers = [(ev, sig) for ev, sig in outsider_items if ref in sig.anchors]
        if not s_peers or not u_peers:
            continue
        leg_sigs = [proof_legacy_sigs.get(ev.id) for ev, _ in s_peers] + [u_sig for _, u_sig in u_peers]
        if not _spelling_only(leg_sigs):
            return False
        for u_ev, u_sig in u_peers:
            if any(side[0][0] != "mapped" for side in u_sig.sides):
                uw = _raw_words(u_ev)
                if not uw or any((sw := _raw_words(s_ev)) and not (uw & sw) for s_ev, _ in s_peers):
                    return False
    return True


def _fx_relative_orient_ok(legacy_grp: Event, orients: dict[str, str], shared: list[str]) -> bool:
    """Kontrola relatívnej orientácie na prieniku staršej legacy skupiny a fx skupiny."""
    if not shared:
        return False
    ref_m = shared[0]
    ref_leg = legacy_grp.orient.get(ref_m)
    ref_fx = orients.get(ref_m)
    if ref_leg not in ("same", "swapped") or ref_fx not in ("same", "swapped"):
        return False
    same_frame = ref_leg == ref_fx
    for m in shared:
        leg_o, fx_o = legacy_grp.orient.get(m), orients.get(m)
        if leg_o not in ("same", "swapped") or fx_o not in ("same", "swapped"):
            return False
        if (leg_o == fx_o) != same_frame:
            return False
    return True


def verify_event_group(event: Event, evidence) -> bool:
    """Publikačný invariant sa znovu odvodí z natívnych zápasov a čerstvého registra."""
    proof = event.identity_proof
    if not evidence.available:
        return False
    if not isinstance(proof, EventIdentityProof) or len(proof.native) < 2:
        return False
    if set(event.members) != proof.native.keys() or proof.native.keys() != proof.signatures.keys():
        return False
    if _denied_members(sorted(proof.native), evidence.denied):
        return False
    if event.sport == "esports" and not event.live:
        titles = getattr(proof, "esport_titles", None)
        # Aj zakladateľ môže mať po refreshi iný titul ako jeho zlúčená kópia.
        if not titles or (event.id, _esport_title(event)) not in titles:
            return False
        if titles != frozenset((mid, _esport_title(ev)) for mid, ev in proof.native.items()):
            return False
        if not _titles_compatible(game for _, game in titles):
            return False
    fx = bool(proof.fixture_scoped)
    if fx and proof.anchor_bridge:
        return False
    founder = _identity.fixture_evidence(event, evidence, fixture_proof=fx)
    if founder is None or not founder.contexts or proof.instance != _instance_id(founder):
        return False
    items = []
    if proof.anchor_bridge:
        # P2: Overená skupina premostená spoločnou auditovanou externou kotvou (trojstavové dt + orientácia).
        shared_anchors = set(founder.anchors)
        for mid, native in proof.native.items():
            sig = _identity.fixture_evidence(native, evidence, fixture_proof=fx)
            if sig is None or not sig.anchors or sig != proof.signatures[mid] or mid != native.id:
                return False
            shared_anchors &= sig.anchors
            if mid == event.id:
                if event.orient.get(mid) != "same":
                    return False
            else:
                rel, min_sc, _margin, dt = _anchor_bridge_orientation(event, founder, native, sig, max_dt=900.0)
                if rel is None or event.orient.get(mid) != rel:
                    return False
                if dt > 120.0 and min_sc < 75:
                    return False
            items.append((native, sig))
        if len({sig.scope[0].lower() for _, sig in items}) != len(items):
            return False
        shared = tuple(sorted(shared_anchors))
        return bool(shared and proof.contexts and set(proof.contexts) <= set(shared))
    for mid, native in proof.native.items():
        sig = _identity.fixture_evidence(native, evidence, fixture_proof=fx)
        if (sig is None or not sig.contexts or sig != proof.signatures[mid] or mid != native.id
                or event.orient.get(mid) != _verified_orientation(founder, sig)):
            return False
        items.append((native, sig))
    if fx:
        return bool(proof.contexts and proof.contexts == _cohort_evidence(items)
                    and _fixture_scoped_group_ok(items, proof, evidence))
    return bool(proof.contexts and proof.contexts == _cohort_evidence(items))

def cohort_compatible(event: Event, evidence, candidates, *, spelling: bool = True) -> bool:
    """Odhalí nový konkurenčný zápas aj medzi dokončením skenu a publikovaním."""
    proof = event.identity_proof
    if not isinstance(proof, EventIdentityProof):
        return False
    if any(not sig.contexts for sig in proof.signatures.values()):
        return False
    fx = bool(proof.fixture_scoped)
    esports = event.sport == "esports" and not event.live
    if (fx or proof.anchor_bridge or esports) and not verify_event_group(event, evidence):
        return False
    first = next(iter(proof.signatures.values()))
    proof_lineage = _identity.fixture_proof_lineage(first) if fx else None
    active_approved = (_fx_approved_members(evidence, proof_lineage) or frozenset()) if (fx and proof_lineage) else frozenset()
    all_proposal_members = (evidence.fixture_members.get(proof_lineage) or frozenset()) if (fx and proof_lineage) else frozenset()
    refs = {ref for sig in proof.signatures.values() for ref in sig.anchors}
    items = [(ev, proof.signatures[mid]) for mid, ev in proof.native.items()]
    mirrors, outside = [], set()
    other_inst: list[tuple[Event, _identity.FixtureEvidence]] = []
    observed = set()
    for native in candidates:
        sig = _identity.fixture_evidence(native, evidence, fixture_proof=fx)
        if native.id in proof.native:
            orig = proof.signatures[native.id]
            if esports and (not proof.esport_titles or (native.id, _esport_title(native)) not in proof.esport_titles):
                return False
            if fx and sig != orig:
                return False
            if sig is None or sig.sides != orig.sides or sig.instance != orig.instance:
                return False
            mirrors.append((native, sig))
            refs.update(sig.anchors)
            if sig == orig:
                observed.add(native.id)
            continue
        if fx and native.id in all_proposal_members:
            if (native.id in active_approved and sig is not None
                    and any(str(r.native).startswith(_identity.FIXTURE_PROOF_PREFIX) for r in sig.records)
                    and _identity.fixture_proof_lineage(sig) == proof_lineage
                    and sig.instance == first.instance):
                refs.update(sig.anchors)
                items.append((native, sig))
                continue
            return False
        if sig is None or (fx and native.id in evidence.fixture_ids):
            observed_sig = _identity.fixture_evidence(native, evidence, observed=True, fixture_proof=fx)
            if observed_sig is not None and observed_sig.instance == first.instance:
                return False
            if fx and native.id in evidence.fixture_ids:
                # Pozorovaný cudzí triplet (aj revokovaný) môže prekryť inštanciu
                # z Pass 1. Neaktívne väzby smú iba vetovať, platné patria aj
                # do rekonštrukcie legacy skupín dotknutých cez outsidera.
                legacy = _identity.fixture_evidence(native, evidence, fixture_proof=False)
                seen = legacy or _identity.fixture_evidence(native, evidence, observed=True, fixture_proof=False)
                if seen is not None and seen.instance == first.instance:
                    return False
                if legacy is not None:
                    other_inst.append((native, legacy))
            if first.instance in _identity.conflicting_instances(native, evidence):
                return False
            outside.update(_identity.trusted_anchors(native, evidence))
            continue
        if sig.instance != first.instance:
            if fx or (spelling and not proof.anchor_bridge):
                other_inst.append((native, sig))
            else:
                outside.update(sig.anchors)
            continue
        if fx:
            return False
        refs.update(sig.anchors)
        items.append((native, sig))
    if proof.anchor_bridge:
        return bool(not refs.intersection(outside) and observed == proof.native.keys()
                    and (not esports or _titles_compatible(_esport_title(ev) for ev, _ in items))
                    and not _denied_members(sorted(ev.id for ev, _ in items), evidence.denied))
    if fx:
        proof_legacy_sigs = {ev.id: _identity.fixture_evidence(ev, evidence, fixture_proof=False)
                             for ev, _ in items}
        anchor_outsiders = [(ev, s) for ev, s in other_inst if s.anchors & refs] if other_inst else []
        if anchor_outsiders:
            if not _fx_anchor_outsiders_safe(items, proof_legacy_sigs, anchor_outsiders,
                                             evidence, evidence.denied, spelling=spelling):
                return False
            # 2-hop kotvové konflikty na sekundárnych kotvách outsiderov (zhoda s Pass 1 `blocked`):
            # akákoľvek kotva outsidera nesmie kolidovať s `outside` (sig is None / fx_ids / konflikt)
            # ani s nekompatibilným/duplicitným peerom z `items + other_inst`.
            outsider_anchors = {a for _, u_sig in anchor_outsiders for a in u_sig.anchors}
            if outsider_anchors & outside:
                return False
            all_legacy_cands = [
                (ev, proof_legacy_sigs[ev.id]) for ev, _ in items if proof_legacy_sigs.get(ev.id) is not None
            ] + list(other_inst)
            for anc in outsider_anchors:
                peers = [(ev, lsig) for ev, lsig in all_legacy_cands if anc in lsig.anchors]
                if len(peers) <= 1:
                    continue
                if len({ev.id for ev, _ in peers}) != len(peers):
                    return False
                if len({lsig.scope[0].lower() for _, lsig in peers}) != len(peers):
                    return False
                if _denied_members(sorted(ev.id for ev, _ in peers), evidence.denied):
                    return False
                if len({lsig.instance for _, lsig in peers}) > 1:
                    if not spelling or not _spelling_only([lsig for _, lsig in peers]):
                        return False
                    for u_ev, u_lsig in peers:
                        if any(side[0][0] != "mapped" for side in u_lsig.sides):
                            utext = _identity.exact_name(u_ev.home) + " " + _identity.exact_name(u_ev.away)
                            uw = set(re.findall(r"[^\W_]{3,}", utext)) or set(re.findall(r"[^\W_]+", utext))
                            if not uw:
                                return False
                            for p_ev, _ in peers:
                                if p_ev.id == u_ev.id:
                                    continue
                                ptext = _identity.exact_name(p_ev.home) + " " + _identity.exact_name(p_ev.away)
                                pw = set(re.findall(r"[^\W_]{3,}", ptext)) or set(re.findall(r"[^\W_]+", ptext))
                                if pw and not (uw & pw):
                                    return False
        # Rekonštrukcia legacy verified kohort nad items + relevantnými other_inst (bez ohľadu
        # na prítomnosť outsiderov): 2+ legacy skupiny (dual-group konflikt typu Wolfsburg/Konyaspor
        # aj vnútorné dual-group), nesúlad relatívnej orientácie fx vs legacy, alebo neoprávnená
        # evikcia ne-zrotovaného člena (St. Pauli + Stake) musia fail-closed.
        item_ids = {ev.id for ev, _ in items}
        outsider_id_set = {ev.id for ev, _ in anchor_outsiders}
        watched_ids = item_ids | outsider_id_set
        leg_by_inst: dict[tuple, list[tuple[Event, _identity.FixtureEvidence]]] = defaultdict(list)
        for ev, _ in items:
            lsig = proof_legacy_sigs.get(ev.id)
            if lsig is not None:
                leg_by_inst[lsig.instance].append((ev, lsig))
        for u_ev, u_sig in other_inst:
            leg_by_inst[u_sig.instance].append((u_ev, u_sig))
        legacy_cohorts = []
        for litems in leg_by_inst.values():
            if len(litems) < 2 or not any(ev.id in watched_ids for ev, _ in litems):
                continue
            lproven = [(ev, lsig) for ev, lsig in litems if lsig.contexts]
            if (len(lproven) >= 2 and _cohort_evidence(litems)
                    and not _denied_members(sorted(ev.id for ev, _ in litems), evidence.denied)):
                legacy_cohorts.append(lproven)
        if len(legacy_cohorts) > 1:
            return False
        if len(legacy_cohorts) == 1:
            lc_ids = {ev.id for ev, _ in legacy_cohorts[0]}
            if not (lc_ids & item_ids):
                return False
            fx_sig_by_id = {ev.id: sig for ev, sig in items}
            shared_leg = [(ev, lsig) for ev, lsig in legacy_cohorts[0] if ev.id in item_ids]
            if len(shared_leg) >= 2:
                ref_ev, ref_lsig = shared_leg[0]
                ref_fxsig = fx_sig_by_id[ref_ev.id]
                for m_ev, m_lsig in shared_leg[1:]:
                    if _verified_orientation(ref_lsig, m_lsig) != _verified_orientation(ref_fxsig, fx_sig_by_id[m_ev.id]):
                        return False
            evicted_items = [(ev, lsig) for ev, lsig in legacy_cohorts[0] if ev.id not in item_ids]
            if evicted_items:
                absent_books = {m.partition(":")[0].lower() for m in (active_approved - item_ids)}
                if not _fx_is_rotated_legacy_eviction_allowed(evicted_items, outsider_id_set, absent_books):
                    return False
    elif not proof.anchor_bridge and other_inst:
        anchor_outsiders = [(ev, s) for ev, s in other_inst if s.anchors & refs]
        if anchor_outsiders:
            if not spelling:
                return False
            for ref in sorted(refs):
                u_peers = [(ev, s) for ev, s in other_inst if ref in s.anchors]
                if not u_peers:
                    continue
                i_by_id: dict[str, tuple[Event, _identity.FixtureEvidence]] = {}
                for ev, s in items:
                    if ref in s.anchors:
                        i_by_id[ev.id] = (ev, s)
                seen_mirror_ids: set[str] = set()
                for ev, s in mirrors:
                    if ref in s.anchors:
                        if ev.id in seen_mirror_ids:
                            return False
                        seen_mirror_ids.add(ev.id)
                        i_by_id[ev.id] = (ev, s)
                if not i_by_id:
                    return False
                all_peers = list(i_by_id.values()) + u_peers
                mids = [ev.id for ev, _ in all_peers]
                if len(set(mids)) != len(mids):
                    return False
                if _denied_members(sorted(mids), evidence.denied):
                    return False
                if not _spelling_only([s for _, s in all_peers]):
                    return False
                for u_ev, u_s in all_peers:
                    unmapped_parts = [
                        raw_side
                        for raw_side, (side_key, _cls) in zip((u_ev.home, u_ev.away), u_s.sides)
                        if side_key[0] != "mapped"
                    ]
                    if not unmapped_parts:
                        continue
                    utext = " ".join(_identity.exact_name(part) for part in unmapped_parts)
                    uw = set(re.findall(r"[^\W_]{3,}", utext)) or set(re.findall(r"[^\W_]+", utext))
                    if not uw:
                        return False
                    for p_ev, _ in all_peers:
                        if p_ev.id == u_ev.id:
                            continue
                        ptext = _identity.exact_name(p_ev.home) + " " + _identity.exact_name(p_ev.away)
                        pw = set(re.findall(r"[^\W_]{3,}", ptext)) or set(re.findall(r"[^\W_]+", ptext))
                        if not pw or not (uw & pw):
                            return False
    return bool(not refs.intersection(outside) and observed == proof.native.keys()
                and _identity_claims_compatible(items + mirrors) and _cohort_evidence(items)
                and not _denied_members(sorted(ev.id for ev, _ in items), evidence.denied))

def current_cohort(event: Event, evidence, now: float, lookup, *, spelling: bool = True) -> bool:
    """Indexované natívne hlavičky, nie znovu celý export alebo fuzzy matcher."""
    from .ingestion.bridge import native_event

    proof = event.identity_proof
    if not isinstance(proof, EventIdentityProof) or not proof.signatures:
        return False
    if proof.fixture_scoped and any(now >= sig.instance[2] for sig in proof.signatures.values()):
        return False
    anchors = {ref for sig in proof.signatures.values() for ref in sig.anchors}
    ids = {(sig.scope[0], mid[len(sig.scope[0]) + 1:]) for mid, sig in proof.signatures.items()}
    first = next(iter(proof.signatures.values()))
    lookup_ids = set(ids)
    if proof.fixture_scoped:
        lin = _identity.fixture_proof_lineage(first)
        if lin is not None:
            for mid in evidence.fixture_members.get(lin, ()):
                if ":" in mid:
                    b, fid = mid.split(":", 1)
                    lookup_ids.add((b, fid))
    instance = first.instance
    names = _identity.candidate_names(first, evidence)
    candidates, incomplete, seen = [], [], set()
    prematch_esports = event.sport == "esports" and not event.live

    def collect(ref_values, *, first_pass=False):
        try:
            rows = lookup(event.sport, event.live, instance[2], ref_values, now,
                          native_ids=lookup_ids, names=names)
            if prematch_esports:
                # Hub číta index až pri iterácii. Neúplný výsledok nesmie potvrdiť
                # tip ani prerušiť apply pred odvolaním predošlej priority.
                rows = tuple(rows)
        except Exception:
            if not prematch_esports:
                raise
            return False
        for book, source, fx in rows:
            key = book, source, fx.id
            if key in seen or (event.live and not fx.live):
                continue
            seen.add(key)
            native = native_event(fx, book, source)
            if native is None:
                if (book, fx.id) in lookup_ids:
                    return False
                incomplete.append((book, source, fx))
                continue
            candidates.append(native)
            if proof.fixture_scoped:
                if (book, fx.id) not in lookup_ids:
                    continue
                # Všetky ID dávky sa čítajú hneď. Nový prúd člena až pri
                # dočítaní kotiev znamená nekonzistentnú snímku.
                if not first_pass:
                    return False
            sig = _identity.fixture_evidence(native, evidence, observed=True,
                                             fixture_proof=bool(proof.fixture_scoped))
            if sig is not None and sig.instance == instance:
                anchors.update(sig.anchors)

    def values(refs):
        return {value for ns, value in refs if ns.startswith("ref:")} | evidence.external_values(refs)

    initial = values(anchors)
    if collect(initial, first_pass=True) is False:
        return False
    primary = values(anchors)
    additional = primary - initial
    if additional and collect(additional) is False:
        return False
    if proof.fixture_scoped:
        # Až teraz poznáme všetkých priamych outsiderov vrátane tých na
        # kotvách navráteného člena. Rovnako ako v cohort_compatible sa
        # ich sekundárne kotvy kontrolujú, ale ďalej už nerozširujú.
        secondary = set()
        for native in candidates:
            if native.id in proof.native or not native.refs:
                continue
            sig = _identity.fixture_evidence(native, evidence)
            if sig is not None and not sig.anchors.isdisjoint(anchors):
                secondary.update(sig.anchors)
        secondary.difference_update(anchors)
        anchors.update(secondary)
        missing = values(secondary) - primary
        if missing and collect(missing) is False:
            return False
    for book, source, fx in incomplete:
        if (fx.identity_extra_headers and instance in _identity.header_instances(
                (book, source), fx.live, fx.identity_extra_headers, evidence)):
            return False
        refs = [(fx.sport, ns, rid) for ns, rid in fx.refs.items()]
        refs.extend(ref for ref in fx.identity_extra_refs if ref[0])
        if book == "FortunaSK" and isinstance(extra := fx.extra.get("sportradar_ids"), (tuple, list)):
            refs.extend((fx.sport, "sportradar", ref) for ref in extra)
        if any(anchors.intersection(_identity.trusted_refs((book, source), sport, ns, rid, evidence))
               for sport, ns, rid in refs):
            return False
    return cohort_compatible(event, evidence, candidates, spelling=spelling)


def _denied_members(members, denied) -> bool:
    return bool(denied and any("|".join((a, b)) in denied
                              for i, a in enumerate(members) for b in members[i + 1:]))


def _spelling_only(sigs) -> bool:
    """Spoločná dôveryhodná kotva na hlavičkách, ktoré sa líšia iba nezamapovaným natívnym zápisom mien
    (rovnaký šport, fáza, výkop, triedy tímov a tvar dvojíc; jeden zápas na stávkovku), nie je konflikt:
    nič jej neodporuje, je len neoverená. Zamapovaní účastníci si nesmú odporovať."""
    if any(s is None for s in sigs) or len({s.scope[0].lower() for s in sigs}) != len(sigs):
        return False
    if len({s.instance[:3] for s in sigs}) != 1:
        return False
    if len({tuple(sorted((side[0] == "pair", cls) for side, cls in s.sides)) for s in sigs}) != 1:
        return False
    persons = [[person for side, _ in s.sides for person in (side[1:] if side[0] == "pair" else (side,))] for s in sigs]
    # iný zápis, nie iný zápas: neoverené mená členov zdieľajú aspoň jedno slovo (Hull – Hull City);
    # pri krátkych 1-2 znakových menách (napr. "XX" / "YY") fallback na [^\W_]+ zabráni prázdnemu prieniku.
    words = [
        (
            {w for kind, key in ps if kind == "name" for w in re.findall(r"[^\W_]{3,}", key)}
            or {w for kind, key in ps if kind == "name" for w in re.findall(r"[^\W_]+", key)}
        )
        for ps in persons
    ]
    if any(a and b and not a & b for a, b in combinations(words, 2)):
        return False
    mapped = sorted(({key for kind, key in ps if kind == "mapped"} for ps in persons), key=len)
    # bez zarovnania strán: zamapované množiny musia tvoriť reťaz (žiadny člen netvrdí iného účastníka)
    return all(a <= b for a, b in zip(mapped, mapped[1:]))


def _verified_candidates(events: list[Event], sigs: dict, evidence) -> tuple[dict, dict, dict, set]:
    """Presný blok inštancie + externý index na detekciu konfliktov naprieč blokmi."""
    instances, anchors, discovery = defaultdict(list), defaultdict(list), defaultdict(list)
    blocked_instances = set()
    for ev in events:
        sig = sigs.get(ev.id)
        if sig is not None:
            instances[sig.instance].append(ev.id)
        else:
            # Neoveriteľná hlavička: blokuj jej pozorovanú inštanciu a všetky rozporné
            # participant-ID možnosti; nikdy ich neber ako pozitívny dôkaz.
            if (observed := _identity.fixture_evidence(ev, evidence, observed=True)) is not None:
                blocked_instances.add(observed.instance)
            blocked_instances.update(_identity.conflicting_instances(ev, evidence))
        for ref in sig.anchors if sig is not None else _identity.trusted_anchors(ev, evidence):
            anchors[(ev.live, *ref)].append(ev.id)
        if ev.identity_source and ev.start is not None and ev.start.utcoffset() is not None:
            # Fuzzy predpony sú výhradne diagnostika. Celý zoznam členov stačí, netvoríme N² párov.
            for prefix in _prefixes(ev.home, ev.away, True):
                if len(prefix) >= 4:
                    discovery[(ev.sport, ev.live, _bucket(ev, 900), prefix)].append(ev.id)
    return instances, anchors, discovery, blocked_instances


def _identity_proposals(a: Event, sa, b: Event, sb, anchor, propose) -> None:
    """Návrh z nezávislej kotvy a existujúceho overeného účastníka/súťaže."""
    if (sa.scope[0] == sb.scope[0] or sa.instance[:3] != sb.instance[:3]
            or any(dict(sb.refs).get(ns, value) != value for ns, value in sa.refs)
            or (sa.competition and sb.competition and sa.competition != sb.competition)
            or ((ac := _league_countries(a.league)) and (bc := _league_countries(b.league))
                and ac.isdisjoint(bc))):
        return
    for left, sl, right, sr in ((a, sa, b, sb), (b, sb, a, sa)):
        witness = {"external": anchor, "native_events": [left.id, right.id],
                   "sources": [sl.scope, sr.scope], "start": sl.instance[2]}
        if not sl.competition and sr.competition:
            if _verified_orientation(sl, sr) is not None:
                if left.live and _score_ok(left, right, _verified_orientation(sl, sr)) is False:
                    continue
                native = left.competition_id or "name:" + _identity.exact_name(left.league)
                if native != "name:":
                    propose(kind="competition", bookmaker=sl.scope[0], source=sl.scope[1],
                            sport=left.sport, native=native, canonical=sr.competition, evidence=witness)
        for j, name in enumerate((left.home, left.away)):
            observed, klass = sl.sides[j]
            if observed[0] != "name":
                continue
            for k in range(2):
                expected, other_class = sr.sides[k]
                if (klass == other_class and expected[0] == "mapped"
                        and sl.sides[1 - j] == sr.sides[1 - k]):
                    if left.live and _score_ok(left, right, "same" if j == k else "swapped") is False:
                        continue
                    propose(kind="participant", bookmaker=sl.scope[0], source=sl.scope[1],
                            sport=left.sport, native=_identity.exact_name(name), canonical=expected[1],
                            evidence=witness)


def _ev_header_sig(ev: Event) -> tuple:
    # fixture_evidence vyžaduje skutočný začiatok a číta timestamp(); rovnosť datetime
    # v rovnakej zóne nerozlíši opakovanú hodinu. Rovnaké polia kontroluje _hsig_matches_list.
    refs = ev.refs
    refs_t = () if not refs else (tuple(refs.items()) if len(refs) == 1 else tuple(sorted(refs.items())))
    return (ev.id, ev.sport, ev.league, ev.home, ev.away, ev.native_start, ev.start, ev.live,
            ev.score, ev.competition_id, refs_t, ev.identity_source, ev.participant_ids,
            ev.identity_extra_refs, ev.identity_extra_headers, ev.identity_conflict,
            ev.esport_game, ev.squad, ev.start_real, ev.start.fold if ev.start is not None else None)


def _proof_sig_key(signatures: dict) -> tuple:
    return tuple(
        (mid, s.scope, s.instance, s.sides, s.competition, s.refs,
         tuple(sorted(s.anchors)) if s.anchors else (),
         tuple((r.kind, r.bookmaker, r.source, r.sport, r.native, r.canonical,
                r.version, r.valid_until) for r in s.records),
         s.participant_ids)
        for mid, s in signatures.items()
    )


def _hsig_matches_list(flat: list[Event], cached: list[tuple]) -> bool:
    if len(flat) != len(cached):
        return False
    for ev, s in zip(flat, cached):
        if (ev.id != s[0] or ev.sport != s[1] or ev.league != s[2] or ev.home != s[3]
                or ev.away != s[4] or ev.native_start != s[5] or ev.start != s[6]
                or ev.live != s[7] or ev.score != s[8] or ev.competition_id != s[9]
                or ev.identity_source != s[11] or ev.participant_ids != s[12]
                or ev.identity_extra_refs != s[13] or ev.identity_extra_headers != s[14]
                or ev.identity_conflict != s[15] or ev.esport_game != s[16] or ev.squad != s[17]
                or ev.start_real != s[18] or (ev.start is not None and ev.start.fold != s[19])):
            return False
        refs = ev.refs
        sr = s[10]
        if not refs:
            if sr:
                return False
        elif not sr:
            return False
        elif len(refs) == 1:
            k, v = next(iter(refs.items()))
            if len(sr) != 1 or sr[0] != (k, v):
                return False
        elif tuple(sorted(refs.items())) != sr:
            return False
    return True


def _copy_verified_decisions(decisions):
    """V riadku z decision() sú meniteľné len dva zoznamy reťazcov a samotný slovník."""
    return [{**d, "members": d["members"].copy(), "reasons": d["reasons"].copy()} for d in decisions]


def resolve_verified(sources: list[list[Event]], *, evidence, memo=None, overrides=None, propose=None,
                     spelling: bool = True, anchor_bridge: bool = False,
                     anchor_auto_dt: float = 120.0, anchor_max_dt: float = 900.0) -> Resolution:
    """Aktívna cesta. Meno, čas a externé ID samy osebe nie sú rozsudok o zápase.

    spelling = parameter profilu `spelling_tolerance` (surebet/match_profiles.py): False vráti správanie c5cc0ed,
    keď každý rozdiel inštancií pri spoločnej kotve je rozpor („iný zápas“).
    anchor_bridge = Wave 1 (P2): trojstavové dt pravidlo nad auditovanými externými kotvami
      (<=120 s auto-verified s jednoznačnou orientáciou a nekonfliktnými menami; 120–900 s iba pri
      silnej obojstrannej koroborácii; >900 s nikdy auto-merge -> `identity_anchor_rescheduled`)."""
    flat = [ev for source in sources for ev in source]
    ev_rev = getattr(evidence, "revision", None)
    opts_key = None
    cur_hsigs = None
    proposal_pairs = []
    if memo is not None and hasattr(memo, "_vp_opts") and ev_rev is not None:
        ov_norm = tuple(sorted(_norm_overrides(overrides).items()))
        denied_raw = getattr(evidence, "denied", None)
        denied_key = tuple(sorted(denied_raw)) if denied_raw else ()
        opts_key = (ev_rev, ov_norm, denied_key, spelling, anchor_bridge, anchor_auto_dt, anchor_max_dt,
                    bool(getattr(evidence, "available", False)), propose is not None)
        if memo._vp_opts == opts_key and _hsig_matches_list(flat, memo._vp_sigs):
            # Podpis zahŕňa aj všetky duplicity v pôvodnom poradí. Ich vetá sú
            # v rozhodnutiach, ale rovnako ako pri plnom výpočte nesmú byť členmi.
            duplicates = memo._vp_duplicates
            by_id_fast = {ev.id: ev for ev in flat if ev.id not in duplicates}
            # Rovnaké poradie kotiev a čerstvý svedok pre každé volanie. Plán
            # nedrží callback, natívne zápasy ani meniteľné slovníky svedkov.
            for a, sa, b, sb, anchor in memo._vp_proposals:
                _identity_proposals(by_id_fast[a], sa, by_id_fast[b], sb, anchor, propose)
            confirmed_fast = []
            for entry in memo._vp_plan:
                if entry[0] == 0:
                    ev = by_id_fast[entry[1]]
                    solo = _copy(ev, snapshot=True)
                    _promote(solo, 0)
                    solo.identity_proof = None
                    solo.registry_revision = ev_rev
                    confirmed_fast.append(solo)
                else:
                    _, fid, peers, sigs_d, inst_id, contexts, ab, adt, fs, psk = entry
                    founder = by_id_fast[fid]
                    g = _copy(founder, snapshot=True)
                    _promote(g, 0)
                    _join_many(g, [(by_id_fast[mid], rel) for mid, rel in peers])
                    proof = EventIdentityProof(
                        {m: by_id_fast[m] for m in g.members}, sigs_d.copy(), inst_id, contexts,
                        anchor_bridge=ab, anchor_dt_sec=adt, fixture_scoped=fs, _sig_key=psk)
                    g.identity_proof = proof
                    g.registry_revision = ev_rev
                    confirmed_fast.append(g)
            memo.calls += 1
            memo.components += memo._vp_stats[0]
            memo.hits += memo._vp_stats[1]
            return Resolution(confirmed_fast, decisions=_copy_verified_decisions(memo._vp_decisions))
        memo.clear_verified_plan()
        cur_hsigs = [_ev_header_sig(ev) for ev in flat]

    duplicates = {mid for mid, n in Counter(ev.id for ev in flat).items() if n > 1}
    events = sorted((ev for ev in flat if ev.id not in duplicates), key=lambda ev: ev.id)
    by_id = {ev.id: ev for ev in events}
    if memo is not None and hasattr(memo, "_ev_sigs"):
        if memo._ev_rev != ev_rev:
            memo._ev_sigs.clear()
            memo._ev_rev = ev_rev
        ev_sigs_cache = memo._ev_sigs
        hsig_by_id = {s[0]: s for s in cur_hsigs} if cur_hsigs is not None and not duplicates else None
        sigs = {}
        for ev in events:
            hsig = hsig_by_id[ev.id] if hsig_by_id is not None else _ev_header_sig(ev)
            cached = ev_sigs_cache.get(ev.id)
            if cached is not None and cached[0] == hsig:
                sigs[ev.id] = cached[1]
            else:
                fe = _identity.fixture_evidence(ev, evidence)
                ev_sigs_cache[ev.id] = (hsig, fe)
                sigs[ev.id] = fe
        # Každé neduplicitné ID tohto výpočtu už má záznam, aj pri chýbajúcom dôkaze.
        if len(ev_sigs_cache) > len(sigs):
            for mid in ev_sigs_cache.keys() - sigs.keys():
                del ev_sigs_cache[mid]
    else:
        sigs = {ev.id: _identity.fixture_evidence(ev, evidence) for ev in events}
    instances, anchors, discovery, blocked_instances = _verified_candidates(events, sigs, evidence)
    for ev in flat if duplicates else ():
        if ev.id not in duplicates:
            continue
        sig = _identity.fixture_evidence(ev, evidence, observed=True)
        if sig is not None:
            blocked_instances.add(sig.instance)
        # Duplicita je konflikt aj keď sa pozorovaný podpis podaril: všetky alternatívne
        # participant-ID inštancie a všetky deklarované externé ID musia byť veto.
        blocked_instances.update(_identity.conflicting_instances(ev, evidence))
        for ref in (sig.anchors if sig is not None else frozenset()) | _identity.trusted_anchors(ev, evidence):
            anchors[(ev.live, *ref)].append(ev.id)
    distinct = evidence.denied | {k for k, v in _norm_overrides(overrides).items() if v == "different"}
    blocked = set()
    decisions = []
    anchor_cohorts: list[tuple[tuple[str, str], list[str], dict[str, str], float]] = []

    def decision(members, reason, outcome="ambiguous"):
        ids = sorted(set(members))
        if len(ids) < 2:
            return
        decisions.append({"a": ids[0], "b": ids[1], "members": ids, "outcome": outcome,
                          "orientation": "unknown", "tier": "identity", "reasons": [reason]})

    for (_live, namespace, ref), members in anchors.items():
        if len(set(members)) > 1 and (any(sigs.get(mid) is None for mid in members)
                                    or len({sigs[mid].instance for mid in members}) > 1):
            if anchor_bridge and len(set(members)) == len(members) and all(sigs.get(mid) is not None for mid in members):
                mids = sorted(members)
                books = [sigs[m].scope[0].lower() for m in mids]
                if len(set(books)) == len(mids) and not _denied_members(mids, distinct):
                    founder_id = mids[0]
                    founder_ev, founder_sig = by_id[founder_id], sigs[founder_id]
                    # Skontroluj max dt v kohorte (trojstavové pravidlo)
                    starts = [sigs[m].instance[2] for m in mids]
                    span_dt = max(starts) - min(starts)
                    if span_dt > anchor_max_dt:
                        # Stav 3 (> 900 s): preložený zápas – nikdy nezlúčiť, neposlať do trvalého distinct,
                        # smerovať do Review Queue ako `identity_anchor_rescheduled`.
                        decision(mids, "identity_anchor_rescheduled", "ambiguous")
                    else:
                        orients = {founder_id: "same"}
                        ok_all = True
                        min_corrob = 100
                        for other_id in mids[1:]:
                            rel, min_sc, _margin, _dt = _anchor_bridge_orientation(
                                founder_ev, founder_sig, by_id[other_id], sigs[other_id], max_dt=anchor_max_dt)
                            if rel is None:
                                ok_all = False
                                break
                            orients[other_id] = rel
                            min_corrob = min(min_corrob, min_sc)
                        if ok_all and founder_ev.sport == "esports" and not founder_ev.live:
                            ok_all = _titles_compatible(_esport_title(by_id[m]) for m in mids)
                        if ok_all and (span_dt <= anchor_auto_dt or min_corrob >= 75):
                            anchor_cohorts.append(((namespace, ref), mids, orients, span_dt))
                        elif ok_all:
                            decision(mids, "identity_anchor_dt_review", "ambiguous")
                        elif spelling and _spelling_only([sigs.get(mid) for mid in mids]):
                            decision(mids, "identity_anchor_unverified_names")
                        else:
                            blocked.update(mids)
                            decision(mids, "identity_anchor_conflict", "distinct")
                else:
                    blocked.update(members)
                    decision(members, "identity_anchor_conflict", "distinct")
            elif (spelling and len(set(members)) == len(members)
                  and not _denied_members(sorted(members), distinct)
                  and _spelling_only([sigs.get(mid) for mid in members])):
                # Rovnaké externé ID, rozdiel len v nezamapovanom zápise mien: neoverené, nie iný zápas.
                decision(members, "identity_anchor_unverified_names")
            else:
                blocked.update(members)
                decision(members, "identity_anchor_conflict", "distinct")
        if propose is not None and len(members) == 2 and not _denied_members(sorted(members), distinct):
            a, b = members
            if a != b and sigs.get(a) is not None and sigs.get(b) is not None:
                if opts_key is not None:
                    proposal_pairs.append((a, sigs[a], b, sigs[b], (namespace, ref)))
                _identity_proposals(by_id[a], sigs[a], by_id[b], sigs[b], (namespace, ref), propose)
    confirmed, grouped = [], set()
    verified_hits_delta = 0
    for instance, members in instances.items():
        if len(members) < 2:
            continue
        if instance in blocked_instances or blocked.intersection(members):
            decision(members, "identity_competing_or_conflicting_instance", "distinct")
            continue
        items = [(by_id[mid], sigs[mid]) for mid in members]
        # Historický rozsudok môže iba zakázať, nikdy potvrdiť nový zápas.
        if _denied_members(members, distinct):
            decision(members, "identity_override_conflict", "distinct")
            continue
        # Člen bez dôkazu (contexts) sa nezlučuje, ale ostáva skontrolovaný vyššie;
        # autorizuje sa len koalícia s vlastným spoločným dôkazom, nikdy tranzitívne.
        proven = [(ev, sig) for ev, sig in items if sig.contexts]
        if memo is not None:
            contexts = memo.verified_contexts(instance, items, _cohort_evidence)
            verified_hits_delta += 1
        else:
            contexts = _cohort_evidence(items)
        if not contexts or len(proven) < 2:
            decision(members, "identity_insufficient_or_competing")
            continue
        if len(proven) < len(items):
            decision(members, "identity_partial_cohort_unverified_member")
        founder, sig = proven[0]
        g = _copy(founder, snapshot=True)
        _promote(g, 0)
        _join_many(g, [(ev, _verified_orientation(sig, member)) for ev, member in proven[1:]])
        sigs_d = {ev.id: s for ev, s in proven}
        g.identity_proof = EventIdentityProof({ev.id: ev for ev, _ in proven},
                                              sigs_d, _instance_id(sig), contexts,
                                              _sig_key=_proof_sig_key(sigs_d))
        confirmed.append(g)
        grouped.update(ev.id for ev, _ in proven)
    if anchor_bridge and anchor_cohorts:
        # P2: Zostav overené kohorty z auditovaných kotiev (trojstavové dt, jednoznačná orientácia).
        # Ak Pass 1 overil vlastnú podmnožinu (napr. 2 z 3 stávkoviek) a 3. má rovnakú auditovanú kotvu
        # bez konfliktu, rozšír skupinu na celú kotvovú kohortu (monotónnosť učenia).
        group_of = {
            mid: idx
            for idx, grp in enumerate(confirmed)
            if grp.identity_proof is not None
            for mid in grp.identity_proof.native
        }
        replaced_idxs: set[int] = set()
        member_anchor_hits = Counter(mid for _, mids, _, _ in anchor_cohorts for mid in mids)
        for anchor_key, mids, orients, span_dt in sorted(anchor_cohorts, key=lambda x: x[1]):
            if any(m in blocked or member_anchor_hits[m] > 1 for m in mids):
                continue
            if all(m in grouped for m in mids):
                continue
            existing_idxs = {group_of[m] for m in mids if m in group_of}
            if len(existing_idxs) > 1:
                continue
            if len(existing_idxs) == 1:
                eidx = next(iter(existing_idxs))
                if eidx in replaced_idxs:
                    continue
                if not set(confirmed[eidx].identity_proof.native.keys()).issubset(mids):
                    continue
            if any(sigs[m].instance in blocked_instances for m in mids):
                decision(mids, "identity_competing_or_conflicting_instance", "distinct")
                continue
            # Každý člen musí byť v rámci svojej inštancie bez druhého zápasu tej istej stávkovky
            if any(len({sigs[x].scope[0].lower() for x in instances[sigs[m].instance]}) != len(instances[sigs[m].instance])
                   for m in mids):
                decision(mids, "identity_competing_or_conflicting_instance", "distinct")
                continue
            shared_ctx = tuple(sorted(frozenset.intersection(*(sigs[m].anchors for m in mids))))
            if not shared_ctx:
                continue
            founder_id = mids[0]
            founder, fsig = by_id[founder_id], sigs[founder_id]
            g = _copy(founder, snapshot=True)
            _promote(g, 0)
            _join_many(g, [(by_id[mid], orients[mid]) for mid in mids[1:]])
            sigs_d = {m: sigs[m] for m in mids}
            g.identity_proof = EventIdentityProof(
                {m: by_id[m] for m in mids},
                sigs_d,
                _instance_id(fsig),
                shared_ctx,
                anchor_bridge=True,
                anchor_dt_sec=span_dt,
                _sig_key=_proof_sig_key(sigs_d),
            )
            if len(existing_idxs) == 1:
                replaced_idxs.add(next(iter(existing_idxs)))
            new_idx = len(confirmed)
            confirmed.append(g)
            for m in mids:
                group_of[m] = new_idx
            grouped.update(mids)
        if replaced_idxs:
            confirmed = [g for idx, g in enumerate(confirmed) if idx not in replaced_idxs]
    # Pass 2 (aditívny fxv1): podmnožinové overenie schválenej dávky (file, proposal).
    # Offline chýbajúca stávkovka ani zrotované ID inej stávkovky nezhodia nedotknutú
    # schválenú podmnožinu; neznáme/zrotované ID sa nikdy neabsorbuje, dual-group
    # konflikty a driftované prítomné hlavičky vždy fail-closed.
    fx_ids = getattr(evidence, "fixture_ids", ()) if getattr(evidence, "available", False) else ()
    if fx_ids:
        present_ids = {ev.id for ev in flat}
        fx_sigs = {}
        fx_conflicts = set()
        for ev in flat:
            if ev.id not in fx_ids:
                continue
            if ev.id in duplicates or ev.identity_conflict:
                observed = _identity.fixture_evidence(ev, evidence, observed=True, fixture_proof=True)
                if observed:
                    fx_conflicts.add(observed.instance)
                continue
            sig = _identity.fixture_evidence(ev, evidence, fixture_proof=True)
            if sig is not None and any(str(r.native).startswith(_identity.FIXTURE_PROOF_PREFIX)
                                       for r in sig.records):
                fx_sigs[ev.id] = sig
            else:
                observed = _identity.fixture_evidence(ev, evidence, observed=True, fixture_proof=True)
                if observed:
                    fx_conflicts.add(observed.instance)
        if fx_sigs:
            from collections import defaultdict as _dd
            fx_by_instance = _dd(list)
            for mid, sig in fx_sigs.items():
                fx_by_instance[sig.instance].append(mid)
            legacy_groups = []
            for grp in confirmed:
                if getattr(grp, "identity_proof", None) is not None and len(grp.members) >= 2:
                    legacy_groups.append(grp)
            legacy_of = {}
            for gi, grp in enumerate(legacy_groups):
                for mid in grp.members:
                    legacy_of[mid] = gi
            fx_taken = set()
            fx_new_groups = []
            fx_replaced = set()
            for inst in sorted(fx_by_instance, key=repr):
                mids = sorted(fx_by_instance[inst])
                mids_set = set(mids)
                if inst in fx_conflicts:
                    continue
                if len(mids) < 2 or set(instances.get(inst, ())) - mids_set:
                    continue
                if any(m in blocked or m in fx_taken for m in mids):
                    continue
                if inst in blocked_instances:
                    continue
                if len({fx_sigs[m].scope[0].lower() for m in mids}) != len(mids):
                    continue
                if not any(by_id[m].identity_source[0] == "TipsportSK" for m in mids):
                    continue
                items = [(by_id[m], fx_sigs[m]) for m in mids]
                contexts = _cohort_evidence(items)
                if not contexts:
                    continue
                proof_holder = EventIdentityProof({m: by_id[m] for m in mids},
                                                  {m: fx_sigs[m] for m in mids},
                                                  _instance_id(fx_sigs[mids[0]]), contexts,
                                                  fixture_scoped=True)
                if not _fixture_scoped_group_ok(items, proof_holder, evidence):
                    continue
                lineage = _identity.fixture_proof_lineage(fx_sigs[mids[0]])
                active_approved = _fx_approved_members(evidence, lineage) or frozenset()
                all_proposal_members = evidence.fixture_members.get(lineage, frozenset())
                # Ak je prítomný niektorý schválený/revokovaný člen tejto dávky mimo mids
                # (driftovaná hlavička, zmena výkopu/tímov/refs, revokácia), fail-closed.
                if any(mid in present_ids and mid not in mids_set for mid in all_proposal_members):
                    continue
                # Outsideri zdieľajúci externú kotvu s niektorým členom mids.
                anchor_peers = {
                    peer for m in mids for ref in fx_sigs[m].anchors
                    for peer in anchors.get((False, *ref), ())
                }
                outsiders = sorted(anchor_peers - mids_set)
                outsider_items = []
                if outsiders:
                    if any(u not in by_id or u in blocked or sigs.get(u) is None for u in outsiders):
                        continue
                    outsider_items = [(by_id[u], sigs[u]) for u in outsiders]
                    if not _fx_anchor_outsiders_safe(items, sigs, outsider_items, evidence, distinct,
                                                     spelling=spelling):
                        continue
                    # 2-hop sekundárne kotvy outsiderov (zhoda s cohort_compatible aj pri rovnakých inštanciách):
                    # duplicitná stávkovka alebo zakázaný pár na sekundárnej kotve outsidera -> fail-closed.
                    outsider_anchors = {ref for _, u_sig in outsider_items for ref in u_sig.anchors}
                    sec_conflict = False
                    for anc in outsider_anchors:
                        peers = anchors.get((False, *anc), ())
                        if len(peers) <= 1:
                            continue
                        if (len(set(peers)) != len(peers)
                                or any(p not in by_id or sigs.get(p) is None for p in peers)
                                or len({sigs[p].scope[0].lower() for p in peers}) != len(peers)
                                or _denied_members(sorted(peers), distinct)):
                            sec_conflict = True
                            break
                    if sec_conflict:
                        continue
                # Kontrola legacy skupín naprieč mids AJ kotvovými outsidermi:
                # 2+ legacy skupiny = dual-group konflikt (Wolfsburg / Konyaspor -> HOLD).
                touched_gis = {legacy_of[x] for x in (*mids, *outsiders) if x in legacy_of}
                if len(touched_gis) > 1:
                    continue
                founder_id = mids[0]
                founder_ev, founder_sig = by_id[founder_id], fx_sigs[founder_id]
                orients = {}
                ok = True
                for m in mids:
                    rel = _verified_orientation(founder_sig, fx_sigs[m])
                    if rel is None:
                        ok = False
                        break
                    orients[m] = rel
                if not ok:
                    continue
                upgrade_idx = None
                evicted_ids: list[str] = []
                if touched_gis:
                    upgrade_idx = next(iter(touched_gis))
                    if upgrade_idx in fx_replaced:
                        continue
                    legacy_grp = legacy_groups[upgrade_idx]
                    legacy_set = set(legacy_grp.members)
                    shared = sorted(legacy_set & mids_set)
                    if not shared or not (mids_set - legacy_set):
                        continue
                    if not _fx_relative_orient_ok(legacy_grp, orients, shared):
                        continue
                    evicted_ids = sorted(legacy_set - mids_set)
                    if evicted_ids:
                        absent_books = {m.partition(":")[0].lower() for m in (active_approved - mids_set)}
                        outsider_id_set = set(outsiders)
                        evicted_items = [(by_id[u], legacy_grp.identity_proof.signatures[u])
                                         for u in evicted_ids if u in by_id
                                         and u in legacy_grp.identity_proof.signatures]
                        if (len(evicted_items) != len(evicted_ids)
                                or not _fx_is_rotated_legacy_eviction_allowed(
                                    evicted_items, outsider_id_set, absent_books)):
                            continue
                if _denied_members(mids, distinct):
                    continue
                if evicted_ids:
                    decision(sorted([*mids, *evicted_ids]), "identity_fx_rotated_member_excluded")
                g = _copy(founder_ev, snapshot=True)
                _promote(g, 0)
                _join_many(g, [(by_id[m], orients[m]) for m in mids[1:]])
                proof_holder._sig_key = _proof_sig_key(proof_holder.signatures)
                g.identity_proof = proof_holder
                fx_new_groups.append((g, upgrade_idx))
                fx_taken.update(mids)
                if upgrade_idx is not None:
                    fx_replaced.add(upgrade_idx)
            for g, upgrade_idx in fx_new_groups:
                if upgrade_idx is not None:
                    old = legacy_groups[upgrade_idx]
                    confirmed = [x for x in confirmed if x is not old]
                    grouped.difference_update(old.members)
                confirmed.append(g)
                grouped.update(g.members)

    if memo is not None:
        memo.sweep_verified(instances)
    seen = {tuple(d["members"]) for d in decisions}
    for members in discovery.values():
        # Kandidát viditeľný v diagnostike, nikdy ako spojenie kurzov alebo svedok.
        pending = tuple(m for m in members if m not in grouped)
        if len(pending) > 1 and pending not in seen and len({
                by_id[m].identity_source[0] for m in pending}) > 1:
            seen.add(pending)
            decision(pending, "identity_unverified_candidate")
    for ev in events:
        if ev.id not in grouped:
            solo = _copy(ev, snapshot=True)
            _promote(solo, 0)
            solo.identity_proof = None
            confirmed.append(solo)
    for group in confirmed:
        group.registry_revision = evidence.revision
    confirmed_sorted = sorted(confirmed, key=lambda ev: ev.id)
    decisions_sorted = sorted(decisions, key=lambda d: (d["members"], d["reasons"]))
    if opts_key is not None and memo is not None:
        plan = []
        for g in confirmed_sorted:
            p = g.identity_proof
            if p is None:
                plan.append((0, g.id))
            else:
                # Founder bol prvý člen pridaný v resolve_verified (`next(iter(g.orient))`).
                fid = next(iter(g.orient))
                peers = tuple((mid, rel) for mid, rel in g.orient.items() if mid != fid)
                plan.append((1, fid, peers, p.signatures.copy(), p.instance, p.contexts,
                             p.anchor_bridge, p.anchor_dt_sec, p.fixture_scoped, p._sig_key))
        memo._vp_sigs = cur_hsigs
        memo._vp_duplicates = duplicates
        memo._vp_plan = plan
        memo._vp_proposals = proposal_pairs
        memo._vp_decisions = _copy_verified_decisions(decisions_sorted)
        memo._vp_stats = (len(instances), verified_hits_delta)
        memo._vp_opts = opts_key
    return Resolution(confirmed_sorted, decisions=decisions_sorted)

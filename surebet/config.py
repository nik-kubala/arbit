"""Nastavenia – čítajú sa z premenných prostredia alebo zo súboru .env."""
from __future__ import annotations

import os
import re
from pathlib import Path


def load_env(path: str = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


try:                                  # schválené jednorazové úpravy .env, ktoré prišli s novou verziou (pozri env_migrations.py)
    from .env_migrations import apply as _apply_env_migrations
    _apply_env_migrations()
except Exception:                     # noqa: BLE001 – zápis .env nesmie zastaviť štart
    pass
load_env()

def _list(name: str, default: str = "") -> list[str]:
    return [s.strip() for s in os.getenv(name, default).split(",") if s.strip()]


def _opt_float(name: str) -> float | None:
    """Nezadaná premenná = None (žiadne explicitné povolenie adaptívneho tempa)."""
    value = os.getenv(name, "").strip()
    return float(value) if value else None


# Športy úplne vypnuté (nesťahujú sa, neporovnávajú, nechodia do Telegramu). 7. 11.: hokej vypnutý na žiadosť
# používateľa, kým nebude druhý účet PulseScore. Prázdne = nič vypnuté.
# 11. 11. 2026: hokej znova zapnutý (používateľ) – kurzy Bet365 naň dodáva vlastný zberač v Chrome, nie PulseScore.
OFF_SPORTS = _list("OFF_SPORTS", "")
_OFF = {s.replace("-", "") for s in OFF_SPORTS}


def _sports(name: str, default: str) -> list[str]:
    return [s for s in _list(name, default) if s.replace("-", "") not in _OFF]


PROVIDERS = _list("PROVIDERS", "fortuna,oddspapi,pulsescore")
# Adaptéry stávkoviek nad jednotným kontraktom (surebet/bookmakers/<kľúč>, docs/ingestion-architecture.md),
# napr. "fortuna". Zapnutý adaptér nahrádza staršie zdroje tej istej stávkovky (INFO.replaces).
BOOKMAKERS = _list("BOOKMAKERS")
# Zber na inom procese/stroji: "fortuna=http://10.0.0.2:8770" – scanner potom adaptér nespúšťa, len číta
# jeho export (python -m surebet.ingestion serve). Viac producentov jednej stávkovky oddeľ "|", napr.
# "tipsport=http://127.0.0.1:8765|http://127.0.0.1:8780" (LIVE receiver + CDP brána); ten istý zdroj
# od dvoch producentov = oba nepoužiteľné (duplicate_producer). Mimo localhost je povinný
# INGEST_REMOTE_TOKEN (iné tajomstvo než INGEST_TOKEN rozšírenia v paneli).
INGEST_REMOTE = dict(s.split("=", 1) for s in _list("INGEST_REMOTE") if "=" in s)
INGEST_REMOTE_TOKEN = os.getenv("INGEST_REMOTE_TOKEN", "")
# Adresár zámkov producentov (server): jedna stávkovka + režim (prematch/live) = jeden aktívny
# producent na stroji; druhý proces sa odmietne spustiť. Prázdne = bez zámkov (vývoj).
INGEST_LOCK_DIR = os.getenv("INGEST_LOCK_DIR", "")
# Server: scanner je len čitateľ. 1 = adaptér, ktorý by bez INGEST_REMOTE zbieral v procese scanneru
# (natívny producent), sa odmietne spustiť – inak by sa popri službe fortuna/tipos objavil druhý producent.
INGEST_REQUIRE_REMOTE = os.getenv("INGEST_REQUIRE_REMOTE", "0") == "1"
# CDP brána zberačov z tools/bet365-cdp (python -m surebet.cdp_gateway, docs/remote-server-deployment.md):
# adresa jej exportu /odds/v1 pre adaptéry nike/doxxbet/synottip/stake a token uploadu zberača
CDP_GATEWAY_URL = os.getenv("CDP_GATEWAY_URL", "http://127.0.0.1:8780")
CDP_INGEST_TOKEN = os.getenv("CDP_INGEST_TOKEN", "")
# Export kontraktu na /odds/v1: vždy pri `python -m surebet.ingestion serve`; scanner ho vystaví s INGEST_SERVE=1
INGEST_SERVE = os.getenv("INGEST_SERVE", "0") == "1"
INGEST_HOST = os.getenv("INGEST_HOST", "127.0.0.1")
INGEST_PORT = int(os.getenv("INGEST_PORT", "8770"))
# Publisher do zjednoteného dashboardu (python -m surebet.ingestion publish, docs/unified-odds-dashboard.md)
PUBLISH_URL = os.getenv("PUBLISH_URL", "")
PUBLISH_TOKEN = os.getenv("PUBLISH_TOKEN", "")
PUBLISH_INSTANCE = os.getenv("PUBLISH_INSTANCE", "main")
PUBLISH_CA_FILE = os.getenv("PUBLISH_CA_FILE", "")
PUBLISH_INTERVAL = float(os.getenv("PUBLISH_INTERVAL", "0.2"))
INGEST_ONCE_SEC = int(os.getenv("INGEST_ONCE_SEC", "900"))    # --once: max. čakanie na prvý úplný prechod zberu
INGEST_LIVE_ONCE_SEC = int(os.getenv("INGEST_LIVE_ONCE_SEC", "180"))   # --live-once: čakanie na prvý LIVE stav
# Pred odoslaním tipu znovu overiť nohy z adaptérov, ktorých kurz je starší ako X s (0 = neoverovať);
# kurz starší ako INGEST_MAX_SEND_AGE_SEC sa po neúspešnom overení neodošle
INGEST_VERIFY_AGE_SEC = int(os.getenv("INGEST_VERIFY_AGE_SEC", "120"))
INGEST_VERIFY_MAX = int(os.getenv("INGEST_VERIFY_MAX", "5"))          # max. zápasov na jeden sken
INGEST_MAX_SEND_AGE_SEC = int(os.getenv("INGEST_MAX_SEND_AGE_SEC", "300"))

# --- Fortuna (adaptér surebet/bookmakers/fortuna; staršie FORTUNA_INTERVAL_SEC/FORTUNA_DETAIL_MAX nižšie
# patria pôvodnému provideru providers/fortuna.py) ---
# Voliteľné filtre (prázdne = VŠETKY športy a turnaje, objavujú sa dynamicky).
# Športy: ID Fortuny (ufo:sprt:0w) alebo názvy scannera (icehockey); turnaje: ufo:tour:…
FORTUNA_SPORTS = _list("FORTUNA_SPORTS")
FORTUNA_TOURNAMENTS = _list("FORTUNA_TOURNAMENTS")
# PRE-MATCH: min. odstup štartov requestov (s) – vlastný pruh, LIVE má FORTUNA_LIVE_MIN_INTERVAL.
# Priepustnosť = min(1/FORTUNA_MIN_INTERVAL, FORTUNA_WORKERS / latencia). Zvyšovať až podľa merania (probe r9).
# Pri 429/503/timeoutoch sa odstup sám zdvojnásobí, po sérii úspechov pomaly vráti (nikdy pod toto minimum).
FORTUNA_MIN_INTERVAL = float(os.getenv("FORTUNA_MIN_INTERVAL", "0.25"))
# Adaptívne tempo (docs/adaptive-bookmaker-rates.md): bez týchto premenných sa envelope nezvyšuje,
# `FORTUNA_MIN_INTERVAL` zostáva štart aj tvrdý strop. Explicitný hard max povoľuje rast.
FORTUNA_INITIAL_RPS = _opt_float("FORTUNA_INITIAL_RPS")
FORTUNA_ADAPTIVE_CEILING_RPS = _opt_float("FORTUNA_ADAPTIVE_CEILING_RPS")
FORTUNA_HARD_MAX_RPS = _opt_float("FORTUNA_HARD_MAX_RPS")
FORTUNA_PREMATCH_MAX_RPS = float(os.getenv("FORTUNA_PREMATCH_MAX_RPS", "10"))  # technický strop, nie povolenie
FORTUNA_RATE_WINDOW_SEC = _opt_float("FORTUNA_RATE_WINDOW_SEC")
FORTUNA_RATE_STATE = os.getenv("FORTUNA_RATE_STATE", "native_rate.json")
FORTUNA_MODE = os.getenv("FORTUNA_MODE", "balanced")          # light | balanced | max (max. pokrytie)
FORTUNA_MARKETS = os.getenv("FORTUNA_MARKETS", "detail")       # detail (fallback prehľad) | overview
FORTUNA_WORKERS = int(os.getenv("FORTUNA_WORKERS", "2"))       # max. súbežných requestov (pool spojení)
# Dávka ID pre prehľad hlavných trhov: overené 2 ID (čiarka/opakovaný/[] parameter); 10/20 až po probe r2
FORTUNA_OVERVIEW_BATCH = int(os.getenv("FORTUNA_OVERVIEW_BATCH", "2"))
# balanced + detail: hlavné trhy použiteľných a ešte neklasifikovaných zápasov sa obnovujú aj dávkovo
FORTUNA_OVERVIEW_REFRESH = os.getenv("FORTUNA_OVERVIEW_REFRESH", "1") == "1"
# typovaný vedľajší kanál: dávka prehľadu hlavných trhov (overené 10/20/50) a strop počtu typov v marketTypeIds
FORTUNA_SIDE_BATCH = int(os.getenv("FORTUNA_SIDE_BATCH", "50"))
FORTUNA_SIDE_TYPE_CAP = int(os.getenv("FORTUNA_SIDE_TYPE_CAP", "64"))
FORTUNA_CODEBOOK_TTL = int(os.getenv("FORTUNA_CODEBOOK_TTL", "21600"))    # obnova codebooku overview typov (s)
FORTUNA_ADAPTIVE = os.getenv("FORTUNA_ADAPTIVE", "0") == "1"   # interval detailu podľa rýchlosti zmien (0.5×–2×)
FORTUNA_CYCLE_SEC = int(os.getenv("FORTUNA_CYCLE_SEC", "120"))          # okno priebežného plánovača
# Kurz platí najviac FORTUNA_MAX_AGE_FACTOR × očakávaný interval obnovy daného zápasu
FORTUNA_MAX_AGE_FACTOR = float(os.getenv("FORTUNA_MAX_AGE_FACTOR", "2"))
FORTUNA_API_BASE = os.getenv("FORTUNA_API_BASE", "https://api.ifortuna.sk/offer")
FORTUNA_WS_BASE = os.getenv("FORTUNA_WS_BASE", "wss://ws-offer.ifortuna.sk/stomp")
# LIVE: REST snímka + WebSocket (SockJS/STOMP). Predvolene vypnuté do overenia na reálnom webe.
FORTUNA_LIVE = os.getenv("FORTUNA_LIVE", "0") == "1"
FORTUNA_LIVE_MIN_INTERVAL = float(os.getenv("FORTUNA_LIVE_MIN_INTERVAL", "0.5"))   # min. odstup LIVE requestov
FORTUNA_LIVE_INITIAL_RPS = _opt_float("FORTUNA_LIVE_INITIAL_RPS")
FORTUNA_LIVE_ADAPTIVE_CEILING_RPS = _opt_float("FORTUNA_LIVE_ADAPTIVE_CEILING_RPS")
FORTUNA_LIVE_HARD_MAX_RPS = _opt_float("FORTUNA_LIVE_HARD_MAX_RPS")
FORTUNA_LIVE_RATE_WINDOW_SEC = _opt_float("FORTUNA_LIVE_RATE_WINDOW_SEC")
FORTUNA_LIVE_SPORTS = _list("FORTUNA_LIVE_SPORTS")       # zber: prázdne = všetky športy (scanner filtruje LIVE_SPORTS)
FORTUNA_LIVE_RECONCILE_SEC = int(os.getenv("FORTUNA_LIVE_RECONCILE_SEC", "90"))   # REST dorovnanie zápasu
FORTUNA_LIVE_DISCOVERY_SEC = int(os.getenv("FORTUNA_LIVE_DISCOVERY_SEC", "120"))
FORTUNA_LIVE_MAX_FIXTURES = int(os.getenv("FORTUNA_LIVE_MAX_FIXTURES", "500"))   # strop odberov market.* (probe r10)
FORTUNA_LIVE_SNAPSHOT_WORKERS = int(os.getenv("FORTUNA_LIVE_SNAPSHOT_WORKERS", "2"))   # súbežné REST snímky LIVE
FORTUNA_LIVE_STALE_SEC = float(os.getenv("FORTUNA_LIVE_STALE_SEC", "25"))         # ticho na WS = STALE
# Zber z bežného Chrome (rozšírenie surebet/fortuna_feed + dashboard na 8768) vystavuje ten istý kontrakt
# na /odds/v1 – scanner ho číta cez INGEST_REMOTE=fortuna=http://127.0.0.1:8768 (žiadna vlastná voľba).
# --- Tipos (adaptér surebet/bookmakers/tipos; BOOKMAKERS=tipos nahradí zberač TIPOS_FEED) ---
# PRE-MATCH: celá ponuka všetkých športov raz za TIPOS_CYCLE_SEC (štart–štart; ~70 požiadaviek, ~40 MB, server
# nekomprimuje). Kurz platí 2 × cyklus. TIPOS_MIN_INTERVAL = min. odstup požiadaviek (s), pri 429/503 sa sám zväčší.
TIPOS_CYCLE_SEC = int(os.getenv("TIPOS_CYCLE_SEC", "180"))
TIPOS_MIN_INTERVAL = float(os.getenv("TIPOS_MIN_INTERVAL", "1.0"))
# Adaptívne tempo: `TIPOS_MIN_INTERVAL` = štart aj tvrdý strop, kým operátor nezadá explicitný hard max.
TIPOS_INITIAL_RPS = _opt_float("TIPOS_INITIAL_RPS")
TIPOS_ADAPTIVE_CEILING_RPS = _opt_float("TIPOS_ADAPTIVE_CEILING_RPS")
TIPOS_HARD_MAX_RPS = _opt_float("TIPOS_HARD_MAX_RPS")
TIPOS_RATE_WINDOW_SEC = _opt_float("TIPOS_RATE_WINDOW_SEC")
TIPOS_RATE_STATE = os.getenv("TIPOS_RATE_STATE", "native_rate.json")
# LIVE: zoznam LIVE zápasov každých X s (vlastný pruh; 15 s, keď všetko pokrýva SignalR detail so všetkými trhmi);
# 0 = LIVE sa nezbiera (ani SignalR)
TIPOS_LIVE_SEC = float(os.getenv("TIPOS_LIVE_SEC", "3"))
TIPOS_LIVE_INITIAL_RPS = _opt_float("TIPOS_LIVE_INITIAL_RPS")
TIPOS_LIVE_ADAPTIVE_CEILING_RPS = _opt_float("TIPOS_LIVE_ADAPTIVE_CEILING_RPS")
TIPOS_LIVE_HARD_MAX_RPS = _opt_float("TIPOS_LIVE_HARD_MAX_RPS")
TIPOS_LIVE_RATE_WINDOW_SEC = _opt_float("TIPOS_LIVE_RATE_WINDOW_SEC")
ODDSPAPI_KEY = os.getenv("ODDSPAPI_KEY", "")
ODDSPAPI_TOURNAMENTS = [int(x) for x in _list("ODDSPAPI_TOURNAMENTS")]
ODDSPAPI_BOOKMAKERS = _list("ODDSPAPI_BOOKMAKERS", "bet365")
PULSESCORE_KEY = os.getenv("PULSESCORE_KEY", "")
# Koľko requestov za sekundu na stávkovku povoľuje plán PulseScore (Pro = 1). Vyšší plán -> zapísať sem.
PULSESCORE_RPS = max(0.1, float(os.getenv("PULSESCORE_RPS", "1")))
# Kam vedú odkazy na Tipsport (kurzy sú z .cz, vsádza sa na .sk) – https://www.tipsport.cz pre českú verziu
TIPSPORT_LINK_DOMAIN = os.getenv("TIPSPORT_LINK_DOMAIN", "https://www.tipsport.sk")
PULSESCORE_SPORTS = _sports("PULSESCORE_SPORTS", "soccer,tennis,basketball,table-tennis")
PULSESCORE_MAX_PAGES = int(os.getenv("PULSESCORE_MAX_PAGES", "4"))
# Ligy (názvy z Tipsport.cz), pre ktoré sa sťahujú aj over/under a handicapy – 1 request na ligu
PULSESCORE_DETAIL_LEAGUES = _list("PULSESCORE_DETAIL_LEAGUES",
    "1. anglická liga,1. španělská liga,1. italská liga,1. německá liga,2. španělská liga,2. italská liga")
# Ako často sa pýtať API s limitom (sekundy). Prepočet podľa limitu a počtu dní je v README.
ODDSPAPI_INTERVAL_SEC = int(os.getenv("ODDSPAPI_INTERVAL_SEC", "3600"))     # 60 min
PULSESCORE_INTERVAL_SEC = int(os.getenv("PULSESCORE_INTERVAL_SEC", "10800"))  # 3 h
EXTENSION_BOOKS = _list("EXTENSION_BOOKS", "fortuna,nike,doxxbet")   # z Chrome rozšírenia
# Pred odoslaním tipu s Tipsportom stiahne rozšírenie zápas priamo z tipsport.sk a tip ide von len ak platí.
# Ak rozšírenie do TIPSPORT_WEB_WAIT s neodpovie (Chrome zavretý), tip ide ako doteraz s poznámkou.
TIPSPORT_WEB_VERIFY = os.getenv("TIPSPORT_WEB_VERIFY", "1") == "1"
# 10. 11. 2026: overenie Bet365 pred odoslaním tipu – automat v Chrome otvorí detail zápasu prednostne (futbal).
BET365_WEB_VERIFY = os.getenv("BET365_WEB_VERIFY", "1") == "1"
BET365_WEB_WAIT = float(os.getenv("BET365_WEB_WAIT", "25"))   # s; bez odpovede ide tip s ⚠️ ako doteraz
# Stránka zápasu „nie je k dispozícii“: 1 = tip zahodiť, 0 = poslať s ⚠️. 10. 11.: pri ITF tenise vedie odkaz z PulseScore
# na mŕtvu adresu, hoci zápas na Bet365 je (Taka Yua – Lomakin: surebet platil aj pri skutočnom kurze 1,63) -> predvolene 0.
BET365_UNAVAILABLE_REJECT = os.getenv("BET365_UNAVAILABLE_REJECT", "0") == "1"
# 11. 11. 2026: Tipsport zo samostatného zberača (zoznamy športov z tipsport.sk) ako zdroj kurzov. 0 = vypnuté.
PULSESCORE_OFF = os.getenv("PULSESCORE_OFF", "0") == "1"   # 1 = PulseScore sa vôbec nepýtať (len vlastné zberače)
GUIDE_URL = os.getenv("GUIDE_URL", "")   # odkaz na celý návod v pripnutej správe (11. 11.: Šimon nechce – prázdne = bez odkazu)
ALERT_CHAT_IDS = [x.strip() for x in os.getenv("ALERT_CHAT_IDS", "").split(",") if x.strip()]   # súkromné chaty (Šimon, Mirko), ID cez /id botovi
ALERT_STALE_MIN = float(os.getenv("ALERT_STALE_MIN", "5"))   # Telegram: zberač X min bez dát / blok stávkovky (0 = vypnuté)
SEEN_LOG = os.getenv("SEEN_LOG", "1") == "1"      # záznam všetkých nájdených surebetov do surebets_seen.jsonl (návrat 0)
TIPSPORT_WEB_FEED = os.getenv("TIPSPORT_WEB_FEED", "1") == "1"
# 11. 11. 2026: Tipos (tipkurz.etipos.sk) zo samostatného zberača (tools/bet365-cdp/tipos.mjs). Bez dát zdroj nič nerobí. Návrat: 0.
TIPOS_FEED = os.getenv("TIPOS_FEED", "1") == "1"
# 12. 11. 2026: Synottip (sport.synottip.sk) – rovnaký zberač ako Tipos (tools/bet365-cdp/tipos.mjs, "synottip" v sites). Návrat: 0.
SYNOTTIP_FEED = os.getenv("SYNOTTIP_FEED", "1") == "1"
# 13. 11. 2026: Stake (stake.com) zo samostatného zberača (tools/bet365-cdp/stake.mjs) – len stávkovka Šimona; tipy idú SÚKROMNE
# (ALERT_CHAT_IDS), nie do platenej skupiny. Porovnáva sa len s tým, čo ponúkajú slovenské stávkovky. Návrat: 0.
STAKE_FEED = os.getenv("STAKE_FEED", "1") == "1"
PRIVATE_BOOKS = [b.lower() for b in _list("PRIVATE_BOOKS", "stake")]     # tipy s nimi idú len do ALERT_CHAT_IDS
STAKE_MIN_PROFIT = float(os.getenv("STAKE_MIN_PROFIT", "2.0"))     # % zisk, od ktorého sa tip pošle súkromne
STAKE_MAX_AGE_SEC = float(os.getenv("STAKE_MAX_AGE_SEC", "120"))   # starší kurz Stake do súkromného tipu nejde
TIPSPORT_WEB_WAIT = float(os.getenv("TIPSPORT_WEB_WAIT", "5"))   # 9. 11.: 8 -> 5 s
# „takmer surebety“ s Tipsportom dotiahnuť z tipsport.sk vopred – max. toľko zápasov za minútu (účet používateľa!)
TIPSPORT_NEAR_PER_MIN = int(os.getenv("TIPSPORT_NEAR_PER_MIN", "6"))
INGEST_MAX_AGE_MIN = float(os.getenv("INGEST_MAX_AGE_MIN", "10"))     # staršie zachytené kurzy ignorovať
FORTUNA_INTERVAL_SEC = int(os.getenv("FORTUNA_INTERVAL_SEC", "5"))   # pauza medzi kolami Fortuny
FORTUNA_DETAIL_MAX = int(os.getenv("FORTUNA_DETAIL_MAX", "40"))    # všetky trhy: max. zápasov za kolo

# Bet365 cez PulseScore (rovnaký PULSESCORE_KEY)
BET365_AFFILIATE_URL = os.getenv("BET365_AFFILIATE_URL", "https://www.365365104.com/?affiliate=365_00930468&utm_source=61833&utm_medium=affiliate&utm_campaign=365_00930468#/ME/X6500")
BET365_SPORTS = _sports("BET365_SPORTS", "soccer,tennis")
# Hokej: detail každého zápasu (3-Way = riadny čas 1/X/2, dvojtip) – páruje sa s Tipsportom (riadny čas)
BET365_HOCKEY_DETAIL = os.getenv("BET365_HOCKEY_DETAIL", "0") == "1"   # vypnuté: limit Bet365 patrí futbalu (7. 11.)
BET365_INTERVAL_SEC = int(os.getenv("BET365_INTERVAL_SEC", "600"))
BET365_DETAIL_LEAGUES = _list("BET365_DETAIL_LEAGUES")      # kľúče typu 'Europe||Portugal Primeira Liga'
BET365_DETAIL_INTERVAL_SEC = int(os.getenv("BET365_DETAIL_INTERVAL_SEC", "1800"))
BET365_DETAIL_HOT_HOURS = float(os.getenv("BET365_DETAIL_HOT_HOURS", "12"))   # ligy so zápasom do X h každé kolo
BET365_DETAIL_WARM_SEC = int(os.getenv("BET365_DETAIL_WARM_SEC", "600"))     # ostatné ligy raz za X s
BET365_DETAIL_WORKERS = int(os.getenv("BET365_DETAIL_WORKERS", "1"))   # 2 = 429 od PulseScore (7. 11.) – nechať 1
# Pred odoslaním prematch surebetu stiahnuť čerstvý detail zápasu z Bet365 (výpis ligy býva starý 20–45 min)
BET365_VERIFY = os.getenv("BET365_VERIFY", "1") == "1"
# 9. 11. 10:07 (používateľ): „nechceme míňať požiadavky na overovanie Bet365, nech sa kurzy overujú niekde inde“ –
# 0 = žiadne /events/{fi} pred odoslaním; filtre (vek kurzu, mimo trhu, starý zápas) ostávajú. 1 = ako predtým.
BET365_VERIFY_FETCH = int(os.getenv("BET365_VERIFY_FETCH", "0"))
# 9. 11. 14:33 (používateľ): tip s Bet365, ktorý nie je s čím porovnať (tenis/volejbal/hokej bez Pinnacle/Betfair/Stake,
# chýba čas kurzu), ide do Telegramu s ⚠️ „Bet365 kurz neoverený“ namiesto zastavenia. 0 = zastaviť ako predtým.
BET365_SEND_UNVERIFIED = int(os.getenv("BET365_SEND_UNVERIFIED", "1"))
# 9. 11. 11:10: pri nepretržitom sťahovaní (52/60 za min) 39× 429 za 53 min aj bez prekrývania – medzera 1,05 s je na hrane
# (sieť posunie príchod 2 requestov do tej istej sekundy na ich strane). Bezpečnejšia medzera medzi začiatkami requestov.
BET365_MIN_GAP_SEC = float(os.getenv("BET365_MIN_GAP_SEC", "1.25"))
# Po 2 odpovediach 429 za sebou (PulseScore kľúč na ~1 min pozastaví) pauza pre všetky requesty Bet365; 0 = po starom
# (4 pokusy po 2/4/6 s do pozastaveného kľúča).
BET365_429_COOLDOWN_SEC = int(os.getenv("BET365_429_COOLDOWN_SEC", "60"))
# 10. 11. 2026: medzera medzi requestami Bet365 sa ráta od KONCA predchádzajúceho (veľké ligy sa sťahujú sekundy) – 0 = po starom
BET365_GAP_FROM_END = os.getenv("BET365_GAP_FROM_END", "0") == "1"   # 10. 11. test 1 h: nepomohlo (306 vs 280× 429/h) -> vypnuté
BET365_VERIFY_AGE_SEC = int(os.getenv("BET365_VERIFY_AGE_SEC", "60"))   # overiť, ak je kurz starší
BET365_VERIFY_MAX = int(os.getenv("BET365_VERIFY_MAX", "6"))             # max. zápasov za jeden sken
BET365_TRACK_SEC = int(os.getenv("BET365_TRACK_SEC", "0"))      # >0 = odoslaný tip: čerstvý Bet365 každých X s s prednosťou (0 = vypnuté)
BET365_VERIFY_PER_MIN = int(os.getenv("BET365_VERIFY_PER_MIN", "30"))   # max. overení za minútu (limit Bet365)
BET365_MAX_SEND_AGE_MIN = int(os.getenv("BET365_MAX_SEND_AGE_MIN", "15"))  # starší kurz Bet365 = neposlať
# Kurz Bet365 vyšší ako férový kurz trhu (Pinnacle/Betfair bez marže) o viac ako X % = skoro isto starý kurz,
# ktorý Bet365 už zmenil (8. 11. Villarreal B pod 3.5: tip 1.6154, na Bet365 1.44). 0 = vypnuté.
BET365_OFFMARKET_PCT = float(os.getenv("BET365_OFFMARKET_PCT", "3"))
BET365_OFFMARKET_SOFT_PCT = float(os.getenv("BET365_OFFMARKET_SOFT_PCT", "8"))   # keď chýba ostrá stávkovka
BET365_EVENT_STALE_PCT = float(os.getenv("BET365_EVENT_STALE_PCT", "10"))
# 9. 11. 2026: odchýlka nad BET365_OFFMARKET_PCT (3 %) už tip nezastaví, len pridá ⚠️ – zastaví až nad týmto (ostré / mäkké)
BET365_OFFMARKET_BLOCK_PCT = float(os.getenv("BET365_OFFMARKET_BLOCK_PCT", "10"))
# 0 = bez ostrej referencie (len Tipsport/Fortuna/Niké/DOXX) tip NIKDY nezastaviť, len ⚠️ – 9. 11. Barrientos/Gomez (štvorhra,
# Bet365 3.75 vs. mäkký férový 2.83 = +32,5 %) používateľ chce dostať s upozornením
BET365_OFFMARKET_SOFT_BLOCK_PCT = float(os.getenv("BET365_OFFMARKET_SOFT_BLOCK_PCT", "0"))   # iný kurz Bet365 v zápase X % nad trhom = zápas starý
BET365_FAIR_OK_MAX_AGE_MIN = int(os.getenv("BET365_FAIR_OK_MAX_AGE_MIN", "15"))  # Bet365 pod trhom smie byť starší (0 = nie)
BET365_VERIFY_SKIP_AT_FAIR = os.getenv("BET365_VERIFY_SKIP_AT_FAIR", "1") == "1"   # neoverovať Bet365, keď sedí s trhom
BET365_VERIFY_SKIP_SILENT = os.getenv("BET365_VERIFY_SKIP_SILENT", "1") == "1"     # neoverovať tiché tipy (len história)
FAIR_BOOKS = _list("FAIR_BOOKS") or ["Pinnacle", "Orbit", "Stake"]
BET365_VERIFY_NEAR = float(os.getenv("BET365_VERIFY_NEAR", "-1.5"))      # overiť aj takmer surebety od X %
# 9. 11.: voľný limit Bet365 (v noci / mimo špičky je využitých ~15 z 60 req/min) – využiť na čerstvejšie kurzy.
# Keď za poslednú minútu išlo menej ako BET365_SPARE_BELOW requestov: detail líg s pauzou BET365_DETAIL_SPARE_SEC
# (namiesto BET365_DETAIL_INTERVAL_SEC) a vzdialenejšie ligy každých BET365_DETAIL_WARM_SPARE_SEC (5 min namiesto 10 min).
BET365_SPARE_BELOW = int(os.getenv("BET365_SPARE_BELOW", "50"))   # 9. 11. 10:10: zapnuté (bez overovania netreba rezervu)           # 0 = vypnuté (ako pred 9. 11.)
BET365_DETAIL_SPARE_SEC = int(os.getenv("BET365_DETAIL_SPARE_SEC", "3"))
BET365_DETAIL_WARM_SPARE_SEC = int(os.getenv("BET365_DETAIL_WARM_SPARE_SEC", "300"))
# Predstih: zápasy blízko surebetu (najlepšie kurzy dávajú zisk od BET365_NEAR_PCT %) – čerstvý detail zápasu Bet365
# (/events/{fi}, čerstvejší ako výpis ligy) na pozadí, len keď je limit voľný (< BET365_NEAR_BELOW za minútu).
# Čerstvý kurz sa použije pri hľadaní surebetov (nie až pri overení) -> surebet sa nájde skôr.
BET365_NEAR_PREFETCH = int(os.getenv("BET365_NEAR_PREFETCH", "0"))   # zatiaľ vypnuté
BET365_OVERLAY = int(os.getenv("BET365_OVERLAY", "0"))   # čerstvý detail Bet365 už pri hľadaní; zatiaľ vypnuté
BET365_NEAR_PCT = float(os.getenv("BET365_NEAR_PCT", "-3"))
BET365_NEAR_BELOW = int(os.getenv("BET365_NEAR_BELOW", "45"))
BET365_NEAR_PER_MIN = int(os.getenv("BET365_NEAR_PER_MIN", "20"))
BET365_NEAR_REFRESH_SEC = int(os.getenv("BET365_NEAR_REFRESH_SEC", "60"))  # ten istý zápas najskôr po X s

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")
SPORTS = [s.strip() for s in os.getenv(
    "SPORTS", "soccer_epl,soccer_germany_bundesliga,basketball_euroleague,tennis_atp_paris"
).split(",") if s.strip()]
REGIONS = os.getenv("REGIONS", "eu,uk")
MARKETS = os.getenv("MARKETS", "h2h")          # "h2h,totals" stojí 2x viac kreditov

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
# 11. 11.: verejný uvítací kanál (info, predplatné, oznámenia, denný prehľad, návod); kanál s tipmi = platené predplatné
TELEGRAM_INFO_CHAT_ID = os.getenv("TELEGRAM_INFO_CHAT_ID", "")      # napr. @nazov_kanala alebo -100…
INFO_DAILY_HOUR = int(float(os.getenv("INFO_DAILY_HOUR", "21") or 0))   # denný prehľad o X:00 (Bratislava), 0 = vypnutý
# LIVE surebety inému botovi/chatu (prázdne = rovnaký ako prematch). Chat ID býva pri všetkých botoch rovnaké.
TELEGRAM_LIVE_TOKEN = os.getenv("TELEGRAM_LIVE_TOKEN", "")
TELEGRAM_LIVE_CHAT_ID = os.getenv("TELEGRAM_LIVE_CHAT_ID", "")

TOTAL_STAKE = float(os.getenv("TOTAL_STAKE", "100"))
CURRENCY = os.getenv("CURRENCY", "€")
STAKE_ROUND = 1.0   # vklady vždy na celé eurá (60,83 -> 61) – pevne, nie je v nastaveniach (6. 11. 2026)
TIMEZONE = os.getenv("TIMEZONE", "Europe/Bratislava")
MIN_PROFIT = float(os.getenv("MIN_PROFIT", "1.0"))    # % – hľadanie, história, tiché tipy
# 9. 11. 2026 (používateľ): do Telegramu len surebety od 3 % vyššie – SPOLOČNÁ spodná hranica pre prematch, LIVE aj 🪙 krypto
# (staršie LIVE_MIN_PROFIT / CRYPTO_MIN_PROFIT v .env nižšie ako toto sa ignorujú); menšie ostanú len v histórii/paneli
SEND_MIN_PROFIT = float(os.getenv("SEND_MIN_PROFIT", "3.0"))   # %
# Moje stávkovky: hlavný tip len z nich (časti názvov, napr. "bet365,tipsport,pinnacle,orbit"); prázdne = všetky
MY_BOOKS = [b.lower() for b in _list("MY_BOOKS")]
# Surebety s týmito stávkovkami neposielať do Telegramu, len uložiť do histórie (skúšobné obdobie)
SILENT_BOOKS = [b.lower() for b in _list("SILENT_BOOKS", "pinnacle,orbit,stake,fortuna,nikesk,doxxbet")]
SILENT_BOOKS += [b for b in PRIVATE_BOOKS if b not in SILENT_BOOKS]   # 13. 11.: tipy so súkromnými stávkovkami idú len do ALERT_CHAT_IDS (main._private_send)
# KRYPTO režim (9. 11. 2026, návrh používateľa): krypto/offshore stávkovky z PulseScore porovnávané LEN medzi sebou,
# vlastné tipy s 🪙 (samostatný Telegram chat/bot voliteľne). Slugy PulseScore, napr. "stake,bcgame,melbet,thunderpick".
# Prázdne = vypnuté. Cloudbet má podľa merania 4. 11. kurzy ~56 min staré – neodporúča sa.
CRYPTO_BOOKS = [b.lower() for b in _list("CRYPTO_BOOKS")]
# časť zobrazovaného názvu stávkovky (book_ok porovnáva podreťazce malými písmenami)
CRYPTO_MATCH = {"bcgame": "bc.game", "1xbet": "1xbet", "betonline": "betonline"}
CRYPTO_NAMES = [CRYPTO_MATCH.get(b, b) for b in CRYPTO_BOOKS]
CRYPTO_MIN_PROFIT = float(os.getenv("CRYPTO_MIN_PROFIT", "3.0"))   # % (nikdy menej ako SEND_MIN_PROFIT)
CRYPTO_MAX_AGE_MIN = float(os.getenv("CRYPTO_MAX_AGE_MIN", "20"))
# Kolo krypto stávkovky z PulseScore raz za X s (Stake/Pinnacle/Orbit z PULSESCORE_BOOKS ostávajú na PULSESCORE_BOOKS_INTERVAL_SEC)
CRYPTO_INTERVAL_SEC = int(os.getenv("CRYPTO_INTERVAL_SEC", "60"))  # starší kurz nepoužiť (0 = bez limitu)
# ZÁZNAM DÁT na backtest (9. 11. 2026): surové odpovede PulseScore týchto stávkoviek sa ukladajú do tap/<kniha>/
# (gzip, raz za TAP_EVERY_SEC, uchováva TAP_KEEP_HOURS). Vetvy sa potom backtestujú prehraním (python -m surebet.replay)
# bez prepínania servera. Predvolene = krypto stávkovky. Prázdne a CRYPTO_BOOKS prázdne = vypnuté.
TAP_BOOKS = [b.lower() for b in _list("TAP_BOOKS")] or [b.lower() for b in _list("CRYPTO_BOOKS")]
TAP_EVERY_SEC = float(os.getenv("TAP_EVERY_SEC", "300"))
TAP_KEEP_HOURS = float(os.getenv("TAP_KEEP_HOURS", "24"))
# ZÁZNAM IDENTÍT (WP0.7, plán 11.3): dáta UŽ stiahnuté v skene sa zapisujú do identity_records/
# (gzip JSONL, súbor na hodinu) na validáciu párovania – bez jediného requestu navyše.
# Vypnuté predvolene (zapína majiteľ). Prematch najviac každých X s, LIVE najviac každých Y s;
# pri dosiahnutí MAX_MB (súčet adresára) sa záznam zastaví (dôvod v surebet.identity_recorder.status()).
IDENTITY_RECORDER = os.getenv("IDENTITY_RECORDER", "0") == "1"
IDENTITY_RECORDER_DIR = os.getenv("IDENTITY_RECORDER_DIR", "identity_records")
IDENTITY_RECORDER_PREMATCH_SEC = float(os.getenv("IDENTITY_RECORDER_PREMATCH_SEC", "300"))
IDENTITY_RECORDER_LIVE_SEC = float(os.getenv("IDENTITY_RECORDER_LIVE_SEC", "60"))
IDENTITY_RECORDER_KEEP_DAYS = float(os.getenv("IDENTITY_RECORDER_KEEP_DAYS", "7"))
IDENTITY_RECORDER_MAX_MB = float(os.getenv("IDENTITY_RECORDER_MAX_MB", "1024"))

# TRVALÝ REGISTER PÁROVANIA (WP2.B1, plán 8.5 / D3): jedno SQLite v pracovnom adresári.
# 1 = resolver číta cachované rozhodnutia (vrstva 2); 0 = bez registra (stateless).
MATCH_STORE = os.getenv("MATCH_STORE", "0") == "1"
MATCH_STORE_FILE = os.getenv("MATCH_STORE_FILE", "match_registry.sqlite3")
MATCH_STORE_BUSY_MS = int(os.getenv("MATCH_STORE_BUSY_MS", "2000"))   # čakanie na zápis (WAL)
MATCH_STORE_LINK_DAYS = float(os.getenv("MATCH_STORE_LINK_DAYS", "14"))    # linky/páry po štarte
MATCH_STORE_ARCHIVE_DAYS = float(os.getenv("MATCH_STORE_ARCHIVE_DAYS", "180"))  # revízie/audit
MATCH_RULE_VERSION = os.getenv("MATCH_RULE_VERSION", "1")              # zmena = re-evaluácia rozhodnutí
# 30. 11. 2026: profily párovania A (produkcia: scanner + Inspector) / B (tieň, len Inspector) – surebet/match_profiles.py.
# Zdieľaný súbor zapisuje iba Inspector; scanner z neho číta produkčný profil (zmena platí bez reštartu) a potvrdzuje
# ho v susednom `*.scanner.json`. Chýbajúci súbor = predvolený produkčný profil (aktuálne pravidlá).
MATCH_PROFILES_FILE = os.getenv("MATCH_PROFILES_FILE", "match_profiles.json")
# VYHODNOTENIE STÁVOK (D5 fáza 3 / WP3.5): rozsahy „šport:rodina“ (napr. tennis:h2h), v ktorých sa kompatibilita
# pravidiel vynucuje (unverified -> PROVISIONAL, incompatible -> INVALID; rozhoduje settlement.py).
# Rozsah bez schválenia vlastníka (APPROVALS v surebet/settlement_profiles.py) sa odmietne s varovaním do logu.
# Prázdne = nič sa nevynucuje (predvolené; „zbierať všetko, triediť málo“). Zmena vyžaduje reštart procesu
# (číta sa pri štarte ako ostatné nastavenia; panel uvádza „zmena vyžaduje reštart“).
SETTLEMENT_ENFORCED = _list("SETTLEMENT_ENFORCED", "")
# Rodiny stávkoviek len na porovnanie (nie sú na zozname legálnych webov ÚRHH, 14. 1. 2026): tip s ich nohou
# ide medzi neisté (dôvod reference_only), nikdy ako potvrdená SK stávka. Prázdne = všetky stávkovky hrateľné.
REFERENCE_ONLY_BOOKS = _list("REFERENCE_ONLY_BOOKS", "bet365")
# 1 = 🪙 tipy posielať do Telegramu; 0 = len zber do crypto_backtest.jsonl (backtest, 9. 11. 2026 predvolené)
CRYPTO_SEND = os.getenv("CRYPTO_SEND", "0") == "1"
# Telegram kalkulačka vkladov: tlačidlo „🧮 Môj vklad“ pod tipmi + príkaz /vklad <suma> (bot číta getUpdates). 0 = vypnuté
TELEGRAM_VKLAD = os.getenv("TELEGRAM_VKLAD", "1") == "1"
TELEGRAM_VKLAD_PRESETS = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", os.getenv("TELEGRAM_VKLAD_PRESETS", "50,100,200,500"))] or [100.0]
TELEGRAM_VKLAD_DEFAULT = TOTAL_STAKE      # kým si chat nenastaví vlastnú sumu
TELEGRAM_CRYPTO_TOKEN = os.getenv("TELEGRAM_CRYPTO_TOKEN", "")      # prázdne = hlavný bot
TELEGRAM_CRYPTO_CHAT_ID = os.getenv("TELEGRAM_CRYPTO_CHAT_ID", "")  # prázdne = hlavný chat
# V hlavnom kanáli sú krypto stávkovky len tiché (história) – nesmú zakryť ani nahradiť tipy Bet365/Tipsport
SILENT_BOOKS += [n for n in CRYPTO_NAMES if n not in SILENT_BOOKS]

# REGIONÁLNE TRHY (10. 11. 2026, návrh používateľa): stávkovky trhu sa porovnávajú LEN medzi sebou, každý trh má vlastný
# Telegram. MARKETS=uk,it… ; MARKET_<ID>_BOOKS = slugy PulseScore; MARKET_<ID>_CHAT_ID / _TOKEN / _NAME. Pozri regional.py.
MARKET_LABELS = {"uk": "UK & Ireland", "us": "US Sportsbooks", "au": "Australia & New Zealand", "de": "Germany & Austria",
                 "eu": "Continental Europe", "fr": "France", "it": "Italy"}
# slugy, ktoré scanner už zbiera inými zdrojmi (nesťahujú sa znova) -> názov stávkovky v scanneri
MARKET_DEFAULT_BOOKS = {     # slugy PulseScore overené 10. 11. 2026 (dokumentácia /api/<slug>/doc-json)
    "uk": "bet365,willhill,ladbrokes,paddypower,betfred,skybet,betfair-sb,betmgm-couk,10bet,betway,starsports,netbet,"
          "unibet-uk,fitzdares-uk,888sport-uk,boylesports-uk",
    "us": "draftkings,fanduel,betmgm,betrivers,hardrock,betparx,borgata",
    "au": "unibetau,sportsbet-com-au,betright,tab,ladbrokes-au,betdeluxe-au,betr-au",
    "de": "betano-de,admiralbet-de,neobet,merkur,betathome,bwin-de,winamax-de,interwetten-de,tipwin-de",
    "eu": "bwin,betmgm-nl,tipsport,chance,mozzart,winamax-es,betano-cz,fortuna-sk,doxxbet-sk",
    "fr": "betclic,unibet-fr,winamax,pmu",
    "it": "sisal,eplay24-it,eurobet-it,betpoint-it,planetwin365-it"}
MARKET_EXISTING = {"bet365": "Bet365", "tipsport": "TipsportCZ", "fortuna-sk": "FortunaSK", "doxxbet-sk": "DOXXbet"}
MARKETS = [m.lower() for m in _list("MARKETS")]
MARKET_SEND = os.getenv("MARKET_SEND", "0") == "1"                  # 0 = len zápis do market_tips.jsonl
MARKET_MIN_PROFIT = float(os.getenv("MARKET_MIN_PROFIT", "3.0"))    # % (nikdy menej ako SEND_MIN_PROFIT)
MARKET_MAX_AGE_MIN = float(os.getenv("MARKET_MAX_AGE_MIN", "10"))   # starší kurz nepoužiť (0 = bez limitu)
MARKET_INTERVAL_SEC = int(os.getenv("MARKET_INTERVAL_SEC", "120"))  # kolo každej stávkovky trhu raz za X s
# len športy, kde trhy znamenajú u všetkých to isté (hokej: riadny čas vs. predĺženie -> zatiaľ nie)
MARKET_SPORTS = _list("MARKET_SPORTS", "soccer,tennis")
MARKET_SPORT_KEYS = {x.replace("-", "") for x in MARKET_SPORTS}
MARKET_DEFS: dict = {}
for _m in MARKETS:
    _slugs = [b.lower() for b in _list(f"MARKET_{_m.upper()}_BOOKS", MARKET_DEFAULT_BOOKS.get(_m, ""))]
    if len(_slugs) >= 2:
        MARKET_DEFS[_m] = {"name": os.getenv(f"MARKET_{_m.upper()}_NAME", "") or MARKET_LABELS.get(_m, _m.upper()),
                           "slugs": _slugs,
                           "token": os.getenv(f"MARKET_{_m.upper()}_TOKEN", ""),
                           "chat": os.getenv(f"MARKET_{_m.upper()}_CHAT_ID", "")}

SHOW_BACKUP = os.getenv("SHOW_BACKUP", "1") == "1"      # pridať do správy záložnú kombináciu
# Pred odoslaním prematch tipu stiahnuť čerstvý detail zápasu z týchto stávkoviek (1 request na zápas)
# Prematch: len zápasy, ktoré začínajú do X hodín (vzdialenejšie majú staré kurzy a zbytočne berú requesty)
MAX_HOURS_AHEAD = float(os.getenv("MAX_HOURS_AHEAD", "168"))  # 7 dní; existujúce .env má prednosť
PULSESCORE_NEAR_HOURS = float(os.getenv("PULSESCORE_NEAR_HOURS", "32"))
PULSESCORE_FAR_INTERVAL_SEC = max(30, float(os.getenv("PULSESCORE_FAR_INTERVAL_SEC", "300")))
HYBRID_ENABLED = os.getenv("HYBRID_ENABLED", "0") == "1"
# 11. 11. 2026: párovanie zápasov v2 (ženy „ž.“, HC/AD/štáty, krátke názvy, posunutý čas) – 0 = pôvodné, kým sa neoverí
MATCH_V2 = os.getenv("MATCH_V2", "0") == "1"

# WP2.C: vrstva 3 (dôkazový model E4..E0 + priradenie) rozhoduje aktívne (1) alebo beží len
# v tieni a aktívne zostáva fáza 1 (0). Default 0, kým brána 11.6.2 (confirmed recall) neprejde.
MATCH_TIER3 = os.getenv("MATCH_TIER3", "0") == "1"
# WP2.0 tieň vrstvy 3 v každom cykle (1) – stojí CPU na skenovacom vlákne; rozdiel inak počíta
# `python -m surebet.match_eval shadow` offline. Default 0.
MATCH_TIER3_SHADOW = os.getenv("MATCH_TIER3_SHADOW", "0") == "1"
# 27. 11. 2026: inkrementálna arbitráž (incremental.ArbMemo) – časti zápasov s nezmenenými kurzami a platnosťou
# sa neprepočítavajú; výsledok je zhodný s plným prepočtom (diferenčné testy). LIVE predvolene plný prepočet:
# pri ~40 % zmien za 3 s pamäť nešetrí (docs/incremental-engine.md). ARB_CHECK_EVERY = každé N-té hľadanie
# porovná s plným prepočtom (pri rozdiele chyba v logu, platí plný prepočet); 0 = bez kontroly.
ARB_INCREMENTAL = os.getenv("ARB_INCREMENTAL", "1") == "1"
ARB_INCREMENTAL_LIVE = os.getenv("ARB_INCREMENTAL_LIVE", "0") == "1"
ARB_CHECK_EVERY = max(0, int(os.getenv("ARB_CHECK_EVERY", "50")))
# Inkrementálne párovanie prematch (incremental_match.MatchMemo): trvalý graf kandidátov, prepáruje sa len komponent
# so zmenenou identitou zápasu; výsledok = plný resolve. LIVE vždy plný resolve (všetky LIVE dvojice v okne sú
# hrany grafu, komponent = celý šport). MATCH_CHECK_EVERY = každý N-tý resolve porovná s plným; 0 = bez kontroly.
MATCH_INCREMENTAL = os.getenv("MATCH_INCREMENTAL", "1") == "1"
MATCH_CHECK_EVERY = max(0, int(os.getenv("MATCH_CHECK_EVERY", "20")))
# 27. 11. 2026: automatický úplný GC (generácia 2) prechádza všetky dlhožijúce objekty (zápasy, kurzy, pamäte enginu) –
# 100 kníh: 4–5 s na zber, ~1× za sken, nájdený cyklický odpad 0 (docs/incremental-engine.md). Trvalý scanner ho preto
# robí sám raz za GC_FULL_SEC (generácie 0/1 ostávajú automatické); 0 = predvolené správanie Pythonu.
GC_FULL_SEC = max(0.0, float(os.getenv("GC_FULL_SEC", "600")))
# Hybrid "v tieni" (10. 11.): bežný sken ostáva nezmenený (Fortuna/DOXXbet z Chrome), vedľa neho sa z rovnakých dát
# spočíta aj hybrid (PulseScore + Chrome) a porovná sa, čo by našiel navyše/menej. Nič sa neposiela.
HYBRID_SHADOW = os.getenv("HYBRID_SHADOW", "0") == "1"
HYBRID_SHADOW_EVERY_SEC = max(10, int(os.getenv("HYBRID_SHADOW_EVERY_SEC", "60")))
HYBRID_PS_MAX_AGE_SEC = max(1, float(os.getenv("HYBRID_PS_MAX_AGE_SEC", "120")))
HYBRID_CHROME_MAX_AGE_SEC = max(1, float(os.getenv("HYBRID_CHROME_MAX_AGE_SEC", "120")))
HYBRID_CHROME_FAR_MAX_AGE_SEC = max(1, float(os.getenv("HYBRID_CHROME_FAR_MAX_AGE_SEC", "360")))
# 10. 11. používateľ: účty má všade a Tipsport smie ísť rovnako ako ostatné -> 10/min a 1 za sken zvýšené na 45/min a 5 za sken
# (strop tempa v Chrome rozšírení ostáva 1 požiadavka/s na kartu tipsport.sk). Návrat: 10 a 1.
HYBRID_TIPSPORT_PER_MIN = max(0, int(os.getenv("HYBRID_TIPSPORT_PER_MIN", "45")))
# 10. 11.: doplňanie starých kurzov z PulseScore cez Chrome – server posiela zoznam zápasov so starým PS (podľa blízkosti k surebetu),
# Chrome ich obnovuje prednostne (detail zápasu každých HYBRID_FILL_SEC). Fortuna max. HYBRID_FILL_FORTUNA zápasov, DOXXbet HYBRID_FILL_DOXX.
HYBRID_FILL_FORTUNA = max(0, int(os.getenv("HYBRID_FILL_FORTUNA", "120")))
HYBRID_FILL_DOXX = max(0, int(os.getenv("HYBRID_FILL_DOXX", "50")))
HYBRID_FILL_SEC = max(10, int(os.getenv("HYBRID_FILL_SEC", "60")))
HYBRID_TIPSPORT_PER_SCAN = max(1, int(os.getenv("HYBRID_TIPSPORT_PER_SCAN", "5")))
# Tipsport: blízke zápasy každé kolo. far_every je záloha pre klientov bez časového plánovania.
TIPSPORT_NEAR_HOURS = float(os.getenv("TIPSPORT_NEAR_HOURS", "24"))
TIPSPORT_FAR_EVERY = int(os.getenv("TIPSPORT_FAR_EVERY", "3"))
VERIFY_BOOKS = [b.lower() for b in _list("VERIFY_BOOKS", "")]          # prázdne = vypnuté (používateľ 6. 11. nechcel)
VERIFY_BOOKS_AGE_SEC = int(os.getenv("VERIFY_BOOKS_AGE_SEC", "30"))   # kurz mladší netreba overovať
VERIFY_BOOKS_MAX = int(os.getenv("VERIFY_BOOKS_MAX", "4"))            # max. zápasov za jeden sken
# 9. 11. 2026 (používateľ): ŽIADNY horný strop zisku – ani prematch, LIVE, krypto, backtest. Chyby dát sa opravujú pri
# príčine (napr. Cloudbet AH), nie stropom. Staré MAX_PROFIT / LIVE_MAX_PROFIT v .env sa ignorujú.
MAX_PROFIT = float("inf")
WARN_ABOVE = float(os.getenv("WARN_ABOVE", "10.0"))   # nad tým poslať s varovaním
INTERVAL_SEC = int(os.getenv("INTERVAL_SEC", "60"))  # sken Fortuny + prepočet
DIAG_INTERVAL_SEC = max(0, float(os.getenv("DIAG_INTERVAL_SEC", "300")))  # diagnostiky (state.json) na pozadí (WP4.2), 0 = vypnuté
RESEND_DELTA = float(os.getenv("RESEND_DELTA", "0.5"))
RESEND_BIG = float(os.getenv("RESEND_BIG", "2.0"))   # zlepšenie o 2 p.b.+ = nová správa, menšie = úprava pôvodnej
EDIT_WINDOW_SEC = int(os.getenv("EDIT_WINDOW_SEC", "300"))   # správu upravovať len do X s od odoslania, potom nová (pípne)
# Tip stále platí, ale zisk klesol aspoň o toľko p. b. -> prepísať pôvodnú správu (nový zisk a vklady). 0 = vypnuté.
RESEND_DROP_DELTA = float(os.getenv("RESEND_DROP_DELTA", "0.5"))
DROP_EDIT_WINDOW_SEC = int(os.getenv("DROP_EDIT_WINDOW_SEC", "3600"))   # ako dlho po odoslaní sa pokles ešte prepisuje
HIGH_PROFIT_MAX_AGE_SEC = int(os.getenv("HIGH_PROFIT_MAX_AGE_SEC", "120"))  # tip nad WARN_ABOVE len s kurzami do X s
# Ignorovať kurzy staršie ako X minút (0 = vypnuté, len sa zobrazí vek kurzu)
MAX_ODDS_AGE_MIN = float(os.getenv("MAX_ODDS_AGE_MIN", "0"))

# LIVE surebety (Tipsport + Bet365 cez PulseScore)
LIVE_ENABLED = os.getenv("LIVE_ENABLED", "1") == "1"
LIVE_INTERVAL_SEC = int(os.getenv("LIVE_INTERVAL_SEC", "3"))
LIVE_SPORTS = _sports("LIVE_SPORTS", "soccer,esports")   # tenis: kurz sa mení po každom bode
LIVE_MIN_PROFIT = float(os.getenv("LIVE_MIN_PROFIT", "3.0"))   # do Telegramu nikdy menej ako SEND_MIN_PROFIT
LIVE_MAX_PROFIT = float("inf")   # bez stropu (9. 11. 2026, používateľ)
LIVE_MAX_AGE_SEC = int(os.getenv("LIVE_MAX_AGE_SEC", "30"))   # starší kurz = ignorovať
LIVE_TIPSPORT_MAX_AGE_SEC = int(os.getenv("LIVE_TIPSPORT_MAX_AGE_SEC", "15"))   # Tipsport live mešká 10–25 s
LIVE_GOAL_COOLDOWN_SEC = int(os.getenv("LIVE_GOAL_COOLDOWN_SEC", "30"))         # po zmene skóre pauza
LIVE_CONFIRM_SEC = float(os.getenv("LIVE_CONFIRM_SEC", "10"))                    # surebet musí vydržať
PROV_QUEUE_MAX = int(os.getenv("PROV_QUEUE_MAX", "100"))   # #7: fronta doručenia neistých tipov (ohraničená)
LIVE_RESEARCH = os.getenv("LIVE_RESEARCH", "1") == "1"    # zbierať live dáta na vyhodnotenie (live_research.jsonl)
# Polymarket (len čítanie kurzov, bez účtu) – zapni pridaním "polymarket" do PROVIDERS
POLYMARKET_DAYS = int(os.getenv("POLYMARKET_DAYS", "7"))              # zápasy na X dní dopredu
POLYMARKET_MIN_USD = float(os.getenv("POLYMARKET_MIN_USD", "20"))     # min. objem na najlepšej cene
POLYMARKET_INTERVAL_SEC = int(os.getenv("POLYMARKET_INTERVAL_SEC", "60"))
# Ďalšie stávkovky z PulseScore (rovnaký kľúč), napr. "ps3838,stake,bcgame,melbet,thunderpick"
PULSESCORE_BOOKS = _list("PULSESCORE_BOOKS")
PULSESCORE_BOOKS_SPORTS = _sports("PULSESCORE_BOOKS_SPORTS", "soccer,tennis,ice-hockey,esports")
PULSESCORE_BOOKS_INTERVAL_SEC = int(os.getenv("PULSESCORE_BOOKS_INTERVAL_SEC", "2"))   # hneď znova
# LIVE aj z ďalších stávkoviek PulseScore (WebSocket), napr. "ps3838" = Pinnacle (kurzy ~0 s staré)
LIVE_BOOKS = _list("LIVE_BOOKS")
# Tipsport.sk LIVE priamo z bežného Chrome (rozšírenie + python -m surebet.tipsport_feed.receiver na tom
# istom počítači). Scanner použije len kurzy, ktoré receiver hlási ako CONNECTED (potvrdene aktuálne).
TIPSPORT_SK_LIVE = os.getenv("TIPSPORT_SK_LIVE", "0") == "1"
TIPSPORT_SK_LIVE_URL = os.getenv("TIPSPORT_SK_LIVE_URL", "http://127.0.0.1:8765")
# Burza (Orbit/Betfair): provízia z výhry a minimálny objem peňazí na najlepšej cene (GBP/USD)
EXCHANGE_COMMISSION = float(os.getenv("EXCHANGE_COMMISSION", "0.03"))
EXCHANGE_MIN_LIQUIDITY = float(os.getenv("EXCHANGE_MIN_LIQUIDITY", "50"))
# Tipsport cez /{sport}/events (všetky ligy so všetkými trhmi). 0 = starý spôsob (ligy + detaily líg)
TIPSPORT_EVENTS_API = os.getenv("TIPSPORT_EVENTS_API", "1") == "1"

# 9. 11.: rozšírenie – "horúce" zápasy blízko surebetu (od EXT_HOT_PCT %) obnovuje každých ~6 s (Fortuna, Niké),
# DOXXbet ~10 s a max. EXT_HOT_MAX_DOXX zápasov (blokuje pri vyššom tempe). Tempo stále stráži strop rozšírenia.
EXT_HOT_PCT = float(os.getenv("EXT_HOT_PCT", "-2"))
EXT_HOT_MAX = int(os.getenv("EXT_HOT_MAX", "15"))
EXT_HOT_MAX_DOXX = int(os.getenv("EXT_HOT_MAX_DOXX", "5"))

# Pilot: iba otvorený futbalový detail Bet365 v Chrome. Predvolene vypnuté.
BET365_CHROME_HYBRID = os.getenv("BET365_CHROME_HYBRID", "0") == "1"
# 10. 11. 2026: Chrome automat číta aj ZOZNAMY zápasov Bet365 (1/X/2) – nezávisle od PulseScore.
# J<číslo> = prehľad oblasti (J99 top ligy, J1 UK, J3 UEFA, J8 Španielsko, J15 Francúzsko, J5 reprezentácie, J17 Európa,
# J13 zvyšok sveta, J12 Amerika), E<číslo> = stránka jednej ligy (číslo z adresy .../D1002/E114288831/G40/).
# Prázdne = zoznamy vypnuté. Platí len pri BET365_CHROME_HYBRID=1.
BET365_CHROME_LISTS = [x.strip() for x in os.getenv("BET365_CHROME_LISTS", "J99,J1,J3,J8,J15,J5,J17,J13,J12").split(",") if x.strip()]
# Tenis (10. 11. 2026): skutočné kurzy Bet365 zo stránok turnajov namiesto oneskorených z PulseScore.
# Koľko tenisových turnajov (stránka turnaja na Bet365, víťaz zápasu) číta automat v Chrome; 0 = vypnuté. Turnaje sa berú
# z odkazov PulseScore, najbližšie zápasy prvé.
# Automat Bet365 v Chrome chvíľu neodpovedá (reštart, aktualizácia rozšírenia): koľko sekúnd tip počká, kým pôjde s ⚠️.
BET365_RUNNER_GRACE_SEC = int(os.getenv("BET365_RUNNER_GRACE_SEC", "120"))
BET365_TENNIS_COMPS = int(os.getenv("BET365_TENNIS_COMPS", "16"))
BET365_LIST_PERIOD = int(float(os.getenv("BET365_LIST_PERIOD", "2002")))     # kód obdobia v adrese prehľadu (F^2002)
BET365_LIST_SEC = float(os.getenv("BET365_LIST_SEC", "180"))                  # ako často ten istý zoznam znova
# staršie kurzy zo zoznamu sa nepoužijú; 11. 11. 2026: 300 -> 600 (kolo nezávislého zberača cez všetky zoznamy trvá dlhšie ako 5 min)
BET365_LIST_MAX_AGE_SEC = float(os.getenv("BET365_LIST_MAX_AGE_SEC", "600"))
# Detail z Chrome smie doplniť Bet365 trhy aj bez PulseScore (zápas sa overí menami a časom). 0 = len s PS kontextom.
BET365_CHROME_STANDALONE = os.getenv("BET365_CHROME_STANDALONE", "1") == "1"
BET365_CHROME_EXTRA_MARKETS = os.getenv("BET365_CHROME_EXTRA_MARKETS", "1") == "1"   # trhy z Chrome, ktoré PulseScore pri zápase nemá
BET365_CHROME_MAX_AGE_SEC = float(os.getenv("BET365_CHROME_MAX_AGE_SEC", "300"))   # platnosť ceny z Chrome pri hľadaní (návrat 120)


# stávkovky trhov, ktoré treba stiahnuť z PulseScore navyše, a tie, čo nepatria do hlavného skenu
MARKET_FETCH = sorted({b for m in MARKET_DEFS.values() for b in m["slugs"]
                       if b not in MARKET_EXISTING and b not in PULSESCORE_BOOKS and b not in CRYPTO_BOOKS})

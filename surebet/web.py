"""Webový ovládací panel scannera (chránený heslom).

    ./venv/bin/python -m surebet.web_setup     # jednorazovo: heslo + služba surebet-web
    ./venv/bin/python -m surebet.web           # ručné spustenie (normálne beží ako služba)

Zámerne NEobsahuje webový terminál – len pevné akcie (štart/stop, nastavenia, aktualizácia).
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, request, send_file, session

from . import envfile

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
log = logging.getLogger("surebet.web")

SERVICE = "surebet"
WEB_SERVICE = "surebet-web"

# Nastavenia, ktoré sa dajú meniť z panelu (bez tajných kľúčov)
SETTINGS = {
    "MIN_PROFIT": ("Min. zisk – hľadanie, história a tiché tipy (%)", "number"),
    "SEND_MIN_PROFIT": ("Min. zisk na poslanie do Telegramu (%) – platí aj pre LIVE a 🪙 krypto", "number"),
    "SILENT_BOOKS": ("Len do histórie, nie do Telegramu – tipy s týmito stávkovkami (1 na riadok, napr. pinnacle, orbit; prázdne = posielať všetko)", "list"),
    "STAKE_MIN_PROFIT": ("Stake: min. zisk na súkromný tip (%)", "number"),
    "SHOW_BACKUP": ("Záložná kombinácia v správe (1 = áno, 0 = nie)", "number"),
    "MAX_HOURS_AHEAD": ("Prematch: len zápasy do X hodín od teraz (168 = 7 dní; 0 = všetky)", "number"),
    "PULSESCORE_NEAR_HOURS": ("PulseScore ďalšie stávkovky: blízke zápasy do X hodín obnovovať každé kolo", "number"),
    "PULSESCORE_FAR_INTERVAL_SEC": ("PulseScore: vzdialenú ponuku obnovovať najskôr po X s (predvolene 300)", "number"),
    "BET365_CHROME_HYBRID": ("Bet365 hybrid: Chrome detail/automat + PulseScore (0/1)", "number"),
    "BET365_CHROME_LISTS": ("Bet365 Chrome: zoznamy zápasov na čítanie 1/X/2 (J99,J1,… oblasti; E<číslo> liga; prázdne = vypnuté)", "text"),
    "BET365_LIST_PERIOD": ("Bet365 Chrome: kód obdobia v adrese prehľadu (predvolene 2002)", "number"),
    "BET365_LIST_SEC": ("Bet365 Chrome: ako často ten istý zoznam znova (s)", "number"),
    "BET365_LIST_MAX_AGE_SEC": ("Bet365 Chrome: max. vek kurzu zo zoznamu (s)", "number"),
    "BET365_CHROME_MAX_AGE_SEC": ("Bet365 Chrome: max. vek kurzu z detailu zápasu (s)", "number"),
    "BET365_CHROME_STANDALONE": ("Bet365 Chrome: detail smie doplniť trhy aj bez PulseScore (0/1)", "number"),
    "HYBRID_SHADOW": ("Hybrid v tieni: spočíta hybrid vedľa ostrého skenu a porovná (0/1), výsledok /api/hybrid-shadow", "number"),
    "HYBRID_ENABLED": ("Hybrid Fortuna a Tipsport: PulseScore + Chrome pre staré/chýbajúce dáta (0/1)", "number"),
    "MATCH_V2": ("Párovanie zápasov v2 – ženy ž., HC/AD, krátke názvy, posunutý čas (0/1); rozdiel v /api/status → match_diff", "number"),
    "HYBRID_PS_MAX_AGE_SEC": ("Hybrid: PulseScore považovať za čerstvý do X sekúnd", "number"),
    "HYBRID_CHROME_MAX_AGE_SEC": ("Hybrid: maximálny vek Chrome kurzu pre zápasy do 32 hodín", "number"),
    "HYBRID_CHROME_FAR_MAX_AGE_SEC": ("Hybrid: maximálny vek Chrome kurzu pre vzdialené zápasy (predvolene 360 s)", "number"),
    "HYBRID_TIPSPORT_PER_MIN": ("Hybrid: najviac cielených obnov starých zápasov Tipsportu za minútu", "number"),
    "TAP_BOOKS": ("Záznam surových dát PulseScore – stávkovky (slugy, každá na nový riadok)", "list"),
    "TAP_KEEP_HOURS": ("Záznam dát – koľko hodín uchovať", "number"),
    "TAP_EVERY_SEC": ("Záznam dát – ako často (s)", "number"),
    "HYBRID_TIPSPORT_PER_SCAN": ("Hybrid: najviac nových žiadostí Tipsportu za jeden sken", "number"),
    "HYBRID_FILL_FORTUNA": ("Hybrid: koľko zápasov Fortuny s PS starými kurzami doplniť z Chrome (0 = vypnuté)", "number"),
    "HYBRID_FILL_DOXX": ("Hybrid: koľko zápasov DOXXbetu s PS starými kurzami doplniť z Chrome (0 = vypnuté)", "number"),
    "HYBRID_FILL_SEC": ("Hybrid: ako často (s) obnoviť doplňaný zápas Fortuny/DOXXbetu", "number"),
    "TIPSPORT_NEAR_HOURS": ("Tipsport: zápasy do X hodín sťahovať každé kolo (0 = vždy všetko)", "number"),
    "VERIFY_BOOKS": ("Pred odoslaním overiť čerstvý kurz (1 na riadok, napr. tipsport, stake; prázdne = vypnuté)", "list"),
    "MY_BOOKS": ("Moje stávkovky – tip len z nich (1 na riadok, napr. bet365, tipsport, pinnacle, orbit; prázdne = všetky)", "list"),
    "WARN_ABOVE": ("Varovanie nad (%)", "number"),
    "TOTAL_STAKE": ("Celkový vklad na surebet", "number"),
    "CURRENCY": ("Mena", "text"),
    "RESEND_DELTA": ("Znova poslať pri zmene zisku o (p. b.)", "number"),
    "EDIT_WINDOW_SEC": ("Zlepšený tip prepísať v pôvodnej správe len do X s od odoslania (potom nová správa)", "number"),
    "HIGH_PROFIT_MAX_AGE_SEC": ("Tip nad „Varovanie nad“ poslať len s kurzami nie staršími ako X s", "number"),
    "OFF_SPORTS": ("Vypnuté športy – nesťahujú sa ani neporovnávajú (napr. ice-hockey; prázdne = všetky zapnuté)", "list"),
    "BET365_HOCKEY_DETAIL": ("Bet365 hokej – detail zápasu (1X2 riadny čas, dvojtip), max. 8 požiadaviek/min (1 = zapnuté)", "text"),
    "BET365_MAX_SEND_AGE_MIN": ("Bet365 – neposlať tip s kurzom starším ako X min", "number"),
    "BET365_OFFMARKET_PCT": ("Bet365 – nad X % nad férovým kurzom Pinnacle/Betfair poslať s ⚠️ (0 = vypnuté)", "number"),
    "BET365_OFFMARKET_BLOCK_PCT": ("Bet365 – nad X % nad férovým kurzom Pinnacle/Betfair/Stake už NEposlať (starý kurz)", "number"),
    "BET365_OFFMARKET_SOFT_BLOCK_PCT": ("Bet365 – nad X % nad mäkkými (Tipsport/Fortuna/Niké/DOXX) už NEposlať (0 = nikdy, len ⚠️)", "number"),
    "BET365_FAIR_OK_MAX_AGE_MIN": ("Bet365 – keď kurz nie je nad trhom Pinnacle/Betfair/Stake, smie byť starý až X min (0 = vypnuté)", "number"),
    "BET365_EVENT_STALE_PCT": ("Bet365 – neposlať, ak je hocijaký iný kurz Bet365 v zápase X % nad trhom (zápas starý, 0 = vypnuté)", "number"),
    "BET365_OFFMARKET_SOFT_PCT": ("Bet365 – to isté, keď chýba Pinnacle/Betfair/Stake: X % nad férovým kurzom Tipsport/Fortuna/Niké/DOXX (0 = vypnuté)", "number"),
    "MAX_ODDS_AGE_MIN": ("Ignorovať kurzy staršie ako (min, 0 = nie)", "number"),
    "LIVE_ENABLED": ("LIVE surebety zapnuté (1 = áno, 0 = nie)", "number"),
    "LIVE_INTERVAL_SEC": ("LIVE – interval (s)", "number"),
    "LIVE_MIN_PROFIT": ("LIVE – min. zisk (%)", "number"),
    "LIVE_MAX_AGE_SEC": ("LIVE – ignorovať kurzy staršie ako (s)", "number"),
    "LIVE_TIPSPORT_MAX_AGE_SEC": ("LIVE – Tipsport kurz max. starý (s)", "number"),
    "LIVE_GOAL_COOLDOWN_SEC": ("LIVE – pauza po zmene skóre (s)", "number"),
    "LIVE_CONFIRM_SEC": ("LIVE – surebet musí vydržať aspoň (s)", "number"),
    "LIVE_SPORTS": ("LIVE – športy", "text"),
    "TIPSPORT_SK_LIVE": ("LIVE – Tipsport.sk z Chrome rozšírenia cez lokálny receiver (1 = áno, 0 = nie)", "number"),
    "TIPSPORT_SK_LIVE_URL": ("LIVE – adresa Tipsport receivera (len tento počítač)", "text"),
    "BOOKMAKERS": ("Adaptéry stávkoviek nad jednotným kontraktom (napr. fortuna); zapnutý adaptér nahradí staršie zdroje tej istej stávkovky", "text"),
    "INGEST_REMOTE": ("Adaptéry – zber v inom procese/stroji (napr. fortuna=http://127.0.0.1:8768; viac producentov oddeľ |; prázdne = zbiera scanner)", "text"),
    "INGEST_LOCK_DIR": ("Adaptéry – adresár zámkov producentov (server; prázdne = bez zámkov)", "text"),
    "CDP_GATEWAY_URL": ("CDP brána zberačov – adresa exportu /odds/v1 (len tento počítač)", "text"),
    "INGEST_VERIFY_AGE_SEC": ("Adaptéry – pred odoslaním overiť kurz starší ako (s)", "number"),
    "INGEST_MAX_SEND_AGE_SEC": ("Adaptéry – neposlať tip s neovereným kurzom starším ako (s; 0 = vypnuté)", "number"),
    "FORTUNA_MODE": ("Fortuna – režim (light = len prehľad, balanced, max = max. pokrytie)", "text"),
    "FORTUNA_MIN_INTERVAL": ("Fortuna PRE-MATCH – min. odstup requestov (s)", "number"),
    "FORTUNA_PREMATCH_MAX_RPS": ("Fortuna PRE-MATCH – technický strop adaptívneho tempa (req/s)", "number"),
    "FORTUNA_WORKERS": ("Fortuna PRE-MATCH – max. súbežných requestov", "number"),
    "FORTUNA_OVERVIEW_BATCH": ("Fortuna PRE-MATCH – zápasov v jednej požiadavke prehľadu (overené 2)", "number"),
    "FORTUNA_SPORTS": ("Fortuna – zber len týchto športov (prázdne = všetky; napr. icehockey,ufo:sprt:0y)", "text"),
    "FORTUNA_LIVE": ("LIVE – Fortuna cez WebSocket (1 = áno, 0 = nie)", "number"),
    "FORTUNA_LIVE_SPORTS": ("LIVE – Fortuna zber len týchto športov (prázdne = všetky)", "text"),
    "TIPOS_CYCLE_SEC": ("Tipos PRE-MATCH – odstup začiatkov úplných prechodov ponuky (s)", "number"),
    "TIPOS_MIN_INTERVAL": ("Tipos – min. odstup requestov (s)", "number"),
    "TIPOS_LIVE_SEC": ("LIVE – Tipos interval zoznamu LIVE zápasov (s; 0 = LIVE vypnuté)", "number"),
    "INTERVAL_SEC": ("Hlavný cyklus (s)", "number"),
    "PULSESCORE_INTERVAL_SEC": ("Tipsport – interval (s)", "number"),
    "BET365_VERIFY_FETCH": ("Bet365 – overovať tip stiahnutím detailu zápasu (1) / nie, len porovnanie s trhom (0)", "number"),
    "BET365_SPARE_BELOW": ("Bet365 – voľný limit: keď za minútu išlo menej ako X requestov, detail líg častejšie (0 = vypnuté)", "number"),
    "BET365_NEAR_PREFETCH": ("Bet365 – predstih: čerstvý detail zápasov blízko surebetu z voľného limitu (1 = áno, 0 = nie)", "number"),
    "BET365_NEAR_PER_MIN": ("Bet365 – predstih: max. zápasov za minútu", "number"),
    "EXT_HOT_PCT": ("Rozšírenie – horúce zápasy (obnova každých ~6 s) od zisku X % (napr. -2)", "number"),
    "TIPSPORT_NEAR_PER_MIN": ("Tipsport – koľko takmer-surebetov za minútu dotiahnuť z tipsport.sk (cez Chrome)", "number"),
    "PULSESCORE_RPS": ("PulseScore – povolené requesty za sekundu na stávkovku (podľa plánu, Pro = 1)", "number"),
    "BET365_INTERVAL_SEC": ("Bet365 hlavné kurzy – interval (s)", "number"),
    "BET365_DETAIL_INTERVAL_SEC": ("Bet365 over/under + handicap – pauza medzi kolami líg (s)", "number"),
    "BET365_DETAIL_HOT_HOURS": ("Bet365 detail – ligy so zápasom do X hodín sťahovať každé kolo", "number"),
    "BET365_DETAIL_WARM_SEC": ("Bet365 detail – ostatné ligy (zápasy neskôr) raz za X s", "number"),
    "TELEGRAM_INFO_CHAT_ID": ("Uvítací (verejný) kanál – @nazov alebo -100… (info, oznámenia, denný prehľad, návod)", "text"),
    "INFO_DAILY_HOUR": ("Denný prehľad do uvítacieho kanála o X:00 (0 = vypnutý)", "number"),
    "GUIDE_URL": ("Odkaz na celý návod v pripnutej správe kanála (verejne zdieľaný dokument)", "text"),
    "ALERT_CHAT_IDS": ("Upozornenia zberačov len súkromne týmto Telegram ID (čiarkou, napr. 123,456) – svoje ID zistíš: napíš botovi súkromne /id", "text"),
    "ALERT_STALE_MIN": ("Upozornenie do Telegramu, keď zberač X minút nepošle dáta alebo ho stávkovka zablokuje (0 = vypnuté)", "number"),
    "PULSESCORE_OFF": ("PulseScore vypnutý: 1 = vôbec sa nepýtať (len vlastné zberače), 0 = zapnutý", "number"),
    "PROVIDERS": ("Zdroje", "providers"),
    "PULSESCORE_SPORTS": ("Tipsport – športy", "text"),
    "BET365_SPORTS": ("Bet365 – športy", "text"),
    "PULSESCORE_BOOKS": ("Ďalšie stávkovky z PulseScore (napr. ps3838,stake,fortuna-sk,nike-sk); fortuna-sk / nike-sk nahradí vlastný zdroj Fortuny / Niké", "text"),
    "PULSESCORE_BOOKS_SPORTS": ("Ďalšie stávkovky – športy", "text"),
    "CRYPTO_BOOKS": ("🪙 KRYPTO – stávkovky porovnávané len medzi sebou (napr. stake,bcgame,melbet,thunderpick; prázdne = vypnuté)", "text"),
    "CRYPTO_MIN_PROFIT": ("🪙 KRYPTO – minimálny zisk (%)", "number"),
    "CRYPTO_INTERVAL_SEC": ("🪙 KRYPTO – kolo každej krypto stávkovky raz za X s (menej záťaže PulseScore kľúča)", "number"),
    "CRYPTO_SEND": ("🪙 KRYPTO – posielať do Telegramu (1 = áno, 0 = len zber na backtest)", "number"),
    "TELEGRAM_VKLAD": ("Telegram: tlačidlo 🧮 Môj vklad + príkaz /vklad (1 = zapnuté, 0 = vypnuté)", "number"),
    "CRYPTO_MAX_AGE_MIN": ("🪙 KRYPTO – max. vek kurzu (min, 0 = bez limitu)", "number"),
    "BET365_TENNIS_COMPS": ("Bet365 – koľko tenisových turnajov číta automat v Chrome (víťaz zápasu; 0 = vypnuté)", "int"),
    "BET365_WEB_VERIFY": ("Bet365 – overiť kurz v Chrome pred odoslaním tipu (1 = áno; futbal)", "number"),
    "BET365_UNAVAILABLE_REJECT": ("Bet365 – stránka zápasu nie je k dispozícii: 1 = tip zahodiť, 0 = poslať s varovaním", "number"),
    "BET365_WEB_WAIT": ("Bet365 – ako dlho čakať na overenie v Chrome (s)", "number"),
    "MARKETS": ("🌍 TRHY – zapnuté trhy (uk,us,au,de,eu,fr,it; prázdne = vypnuté)", "text"),
    "MARKET_SEND": ("🌍 TRHY – posielať do Telegramu (1 = áno, 0 = len zápis do market_tips.jsonl)", "number"),
    "MARKET_MIN_PROFIT": ("🌍 TRHY – minimálny zisk (%)", "number"),
    "MARKET_MAX_AGE_MIN": ("🌍 TRHY – max. vek kurzu (min)", "number"),
    "MARKET_INTERVAL_SEC": ("🌍 TRHY – kolo každej stávkovky raz za X s", "number"),
    "MARKET_SPORTS": ("🌍 TRHY – športy (soccer,tennis)", "text"),
    "MARKET_UK_BOOKS": ("🌍 UK & Ireland – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_US_BOOKS": ("🌍 US Sportsbooks – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_AU_BOOKS": ("🌍 Australia & NZ – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_DE_BOOKS": ("🌍 Germany & Austria – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_EU_BOOKS": ("🌍 Continental Europe – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_FR_BOOKS": ("🌍 France – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "MARKET_IT_BOOKS": ("🌍 Italy – stávkovky (prázdne = predvolený zoznam; slugy PulseScore čiarkou)", "text"),
    "LIVE_BOOKS": ("LIVE aj z ďalších stávkoviek (napr. ps3838,orbitxch)", "text"),
    "EXCHANGE_COMMISSION": ("Burza (Orbit) – provízia z výhry, napr. 0.03 = 3 %", "number"),
    "EXCHANGE_MIN_LIQUIDITY": ("Burza – min. objem na najlepšej cene", "number"),
    "PULSESCORE_DETAIL_LEAGUES": ("Tipsport – ligy s over/under a handicapom (1 na riadok)", "list"),
    "BET365_DETAIL_LEAGUES": ("Bet365 – ligy s over/under a handicapom (1 na riadok)", "list"),
    "TIPSPORT_LINK_DOMAIN": ("Tipsport – odkazy vedú na (https://www.tipsport.sk alebo .cz)", "text"),
    "GITHUB_REPO": ("GitHub repozitár (vlastník/názov)", "text"),
    "GITHUB_BRANCH": ("GitHub vetva", "text"),
    "IDENTITY_RECORDER": ("Záznam identít na validáciu párovania (1 = zapnuté, 0 = vypnuté; bez ďalších requestov)", "number"),
    "IDENTITY_RECORDER_PREMATCH_SEC": ("Záznam identít – prematch najviac každých X s", "number"),
    "IDENTITY_RECORDER_LIVE_SEC": ("Záznam identít – LIVE najviac každých X s", "number"),
    "IDENTITY_RECORDER_KEEP_DAYS": ("Záznam identít – koľko dní uchovávať", "number"),
    "IDENTITY_RECORDER_MAX_MB": ("Záznam identít – limit veľkosti (MB); pri dosiahnutí sa zastaví", "number"),
    "MATCH_STORE": ("Register párovania SQLite – cache rozhodnutí, review, aliasy (1 = zapnuté, 0 = bez registra)", "number"),
    "MATCH_TIER3": ("Párovanie vrstvou 3 – dôkazový model aktívne (1); 0 = pôvodné pravidlá, kým brána recall neprejde", "number"),
    "MATCH_TIER3_SHADOW": ("Tieň vrstvy 3 v každom cykle (1 = počítať rozdiely, stojí CPU; 0 = len offline report)", "number"),
    "ARB_INCREMENTAL": ("Inkrementálna arbitráž prematch – neprepočítavať nezmenené zápasy (1 = zapnuté, 0 = plný prepočet)", "number"),
    "ARB_INCREMENTAL_LIVE": ("Inkrementálna arbitráž LIVE (1 = zapnuté, 0 = plný prepočet; pri častých zmenách nešetrí)", "number"),
    "ARB_CHECK_EVERY": ("Inkrementálna arbitráž – každé N-té hľadanie porovnať s plným prepočtom (0 = bez kontroly)", "int"),
    "MATCH_INCREMENTAL": ("Inkrementálne párovanie prematch – prepárovať len zápasy so zmenenou identitou (1 = zapnuté, 0 = plný resolve)", "number"),
    "MATCH_CHECK_EVERY": ("Inkrementálne párovanie – každý N-tý resolve porovnať s plným (0 = bez kontroly)", "int"),
    "DIAG_INTERVAL_SEC": ("Diagnostiky do state.json na pozadí každých X s (0 = vypnuté)", "number"),
    "PROV_QUEUE_MAX": ("Neisté tipy – max. dĺžka fronty doručenia operátorom", "number"),
    "SETTLEMENT_ENFORCED": ("Vynucované pravidlá vyhodnotenia – rozsahy šport:rodina, 1 na riadok (len so schválením vlastníka v settlement_profiles.py)", "list"),
    "REFERENCE_ONLY_BOOKS": ("Stávkovky len na porovnanie (nie na zozname legálnych webov ÚRHH) – tip s ich nohou ide medzi neisté, 1 na riadok (predvolené bet365; prázdne = všetky hrateľné)", "list"),
}
# Výber stávkoviek zaškrtávaním (slug PulseScore, názov). Kľúč = nastavenie, ktoré sa tým plní.
BOOK_CHOICES = {
    "PULSESCORE_BOOKS": {
        "title": "Stávkovky z PulseScore – porovnávajú sa s ostatnými",
        "items": [["ps3838", "Pinnacle"], ["orbitxch", "Betfair (Orbit)"], ["stake", "Stake"],
                  ["fortuna-sk", "Fortuna SK"], ["doxxbet-sk", "DOXXbet"], ["nike-sk", "Niké"],
                  ["chance", "Chance"], ["mozzart", "Mozzart"]]},
    "CRYPTO_BOOKS": {
        "title": "🪙 Krypto stávkovky – porovnávajú sa len medzi sebou (Stake sem nedávaj)",
        "items": [["bcgame", "BC.Game"], ["cloudbet", "Cloudbet"], ["thunderpick", "Thunderpick"],
                  ["betonline", "BetOnline"], ["bovada", "Bovada"], ["melbet", "Melbet"],
                  ["1xbet", "1xBet"]]},
}

SECRETS = {"PULSESCORE_KEY": "PulseScore API kľúč", "TELEGRAM_TOKEN": "Telegram token",
           "TELEGRAM_CHAT_ID": "Telegram chat ID",
           "TELEGRAM_LIVE_TOKEN": "Telegram token pre LIVE bota (prázdne = rovnaký bot)",
           "TELEGRAM_LIVE_CHAT_ID": "Telegram chat ID pre LIVE (prázdne = rovnaké)",
           "TELEGRAM_CRYPTO_TOKEN": "Telegram token pre 🪙 KRYPTO tipy (prázdne = hlavný bot)",
           "TELEGRAM_CRYPTO_CHAT_ID": "Telegram chat ID pre 🪙 KRYPTO (prázdne = hlavný chat)",
           "MARKET_UK_CHAT_ID": "🌍 UK & Ireland – Telegram chat ID",
           "MARKET_UK_TOKEN": "🌍 UK & Ireland – Telegram token (prázdne = hlavný bot)",
           "MARKET_US_CHAT_ID": "🌍 US Sportsbooks – Telegram chat ID",
           "MARKET_US_TOKEN": "🌍 US Sportsbooks – Telegram token (prázdne = hlavný bot)",
           "MARKET_AU_CHAT_ID": "🌍 Australia & NZ – Telegram chat ID",
           "MARKET_AU_TOKEN": "🌍 Australia & NZ – Telegram token (prázdne = hlavný bot)",
           "MARKET_DE_CHAT_ID": "🌍 Germany & Austria – Telegram chat ID",
           "MARKET_DE_TOKEN": "🌍 Germany & Austria – Telegram token (prázdne = hlavný bot)",
           "MARKET_EU_CHAT_ID": "🌍 Continental Europe – Telegram chat ID",
           "MARKET_EU_TOKEN": "🌍 Continental Europe – Telegram token (prázdne = hlavný bot)",
           "MARKET_FR_CHAT_ID": "🌍 France – Telegram chat ID",
           "MARKET_FR_TOKEN": "🌍 France – Telegram token (prázdne = hlavný bot)",
           "MARKET_IT_CHAT_ID": "🌍 Italy – Telegram chat ID",
           "MARKET_IT_TOKEN": "🌍 Italy – Telegram token (prázdne = hlavný bot)",
          "INGEST_REMOTE_TOKEN": "Token exportu kurzov /odds/v1 (povinný pri zbere na inom stroji)",
          "CDP_INGEST_TOKEN": "Token uploadu CDP zberača do brány (SUREBET_TOKEN zberača)",
           "PUBLISH_TOKEN": "Token producenta pre zjednotený dashboard (python -m surebet.ingestion publish)",
           "GITHUB_TOKEN": "GitHub token (len čítanie repozitára)"}
PROVIDER_CHOICES = ["pulsescore", "bet365", "bet365detail", "extension", "polymarket", "fortuna", "oddspapi"]
UPDATE_ALLOWED_TOP = {"surebet", "README.md", "requirements.txt", ".env.example", "fortuna_tournaments.txt",
                      ".gitignore", "CLAUDE.md"}

# ---------------------------------------------------------------- heslo a prihlásenie

def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 300_000)
    return f"pbkdf2${300_000}${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, it, salt, h = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), h)
    except (ValueError, AttributeError):
        return False


_fails: dict[str, list[float]] = {}


def _locked(ip: str) -> bool:
    now = time.time()
    _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 600]
    return len(_fails[ip]) >= 5


# ---------------------------------------------------------------- systém

def _run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, f"{cmd[0]} nie je dostupný (beží panel na Linuxe so systemd?)"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "časový limit"


def service_state() -> str:
    code, out = _run(["systemctl", "is-active", SERVICE])
    first = out.splitlines()[0].strip() if out else ""
    known = {"active", "inactive", "failed", "activating", "deactivating", "reloading"}
    return first if first in known else "nedostupné"


def _restart_later(*units: str) -> None:
    def go():
        time.sleep(1.5)
        for u in units:
            _run(["systemctl", "restart", u], timeout=60)
    threading.Thread(target=go, daemon=True).start()


def _mask(v: str) -> str:
    return "" if not v else ("••••" + v[-4:] if len(v) > 6 else "••••")


# ---------------------------------------------------------------- aplikácia

def create_app() -> Flask:
    env = envfile.read()
    if not env.get("WEB_PASSWORD_HASH"):
        raise SystemExit("Panel nemá heslo. Nastav WEB_PASSWORD_HASH v .env (hodnota zo surebet.web.hash_password).")
    app = Flask(__name__)
    app.secret_key = env.get("WEB_SECRET") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=env.get("WEB_HTTPS") == "1",
                      PERMANENT_SESSION_LIFETIME=7 * 24 * 3600,
                      MAX_CONTENT_LENGTH=25 * 1024 * 1024)

    @app.before_request
    def guard():
        if request.path in ("/login", "/four-twenties", "/four-twenties-2"):   # predajná stránka je verejná
            return None
        if request.path in ("/api/ingest", "/api/ingest-wanted", "/api/ingest-verify", "/api/extension-heartbeat"):   # rozšírenie: token
            tok = envfile.read().get("INGEST_TOKEN", "")
            if not tok or not hmac.compare_digest(request.headers.get("X-Ingest-Token", ""), tok):
                return jsonify(error="Zlý token"), 403
            return None
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="Neprihlásený"), 401
            return redirect("/login")
        # ochrana proti CSRF: POST musí mať vlastnú hlavičku (cudzí web ju poslať nevie)
        if request.method == "POST" and request.headers.get("X-Panel") != "1":
            return jsonify(error="Chýba hlavička"), 403
        return None

    @app.after_request
    def headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/login", methods=["GET", "POST"])
    def login():
        err = ""
        if request.method == "POST":
            ip = request.remote_addr or "?"   # nie X-Forwarded-For – ten si vie ktokoľvek podvrhnúť
            if _locked(ip):
                err = "Priveľa pokusov. Skús o 10 minút."
            elif check_password(request.form.get("password", ""), envfile.read().get("WEB_PASSWORD_HASH", "")):
                session.clear()
                session["ok"] = True
                session.permanent = True
                return redirect("/")
            else:
                _fails.setdefault(ip, []).append(time.time())
                time.sleep(1)
                err = "Nesprávne heslo."
        return Response(LOGIN_HTML.replace("{{ERR}}", err), mimetype="text/html")

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify(ok=True)

    @app.get("/")
    def index():
        return Response(APP_HTML, mimetype="text/html")

    @app.get("/api/status")
    def status():
        from .match_store import evidence_snapshot

        now = time.time()
        evidence = evidence_snapshot(now=now)

        def load(name):
            try:
                state = json.loads(Path(name).read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                return {}
            matched_registry = evidence.available and state.get("identity_registry_revision") == evidence.revision
            for field in ("surebets", "provisional"):
                rows = []
                for sb in state.get(field, ()):
                    if not matched_registry or sb.get("identity_verified") is not True:
                        continue
                    sb.pop("identity_valid_until", None)
                    sb.pop("total_stake", None)
                    sb.update(identity_verified=False, identity_verified_at_scan=True, actionable=False)
                    for leg in sb["legs"]:
                        for key in ("link", "slip", "stake"):
                            leg.pop(key, None)
                    rows.append(sb)
                state[field] = rows
            state["surebets_count"] = len(state["surebets"])
            return state
        return jsonify(service=service_state(), state=load("state.json"), live=load("live_state.json"), now=now)

    @app.get("/api/health")
    def health():
        """Kontrola, či všetko ide ako má: scanner, zdroje a ich čerstvosť, nastavenia, odoslané tipy, chyby."""
        def load(name):
            try:
                return json.loads(Path(name).read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                return {}
        checks = []

        def add(level, title, detail=""):
            checks.append({"level": level, "title": title, "detail": detail})
        now = time.time()
        st, lv = load("state.json"), load("live_state.json")
        svc = service_state()
        add("ok" if svc == "active" else "bad", f"Scanner: {svc}",
            "" if svc == "active" else "Služba nebeží – klikni Reštartovať alebo pozri Log.")
        if st.get("updated"):
            age = now - st["updated"]
            add("ok" if age < 180 else "warn" if age < 600 else "bad", f"Posledný prematch sken pred {age:.0f} s",
                "" if age < 180 else "Sken by mal byť aspoň raz za 1–2 min.")
        else:
            add("bad", "Prematch sken ešte nezapísal stav")
        if st.get("scan_seconds") is not None:
            sd = st["scan_seconds"]
            add("ok" if sd < 60 else "warn", f"Prematch sken trval {sd:.0f} s",
                "" if sd < 60 else "Po reštarte je prvý sken dlhší (čaká na zdroje, max. ~1,5 min). Ak sa to opakuje, pošli Log.")
        if lv.get("updated"):
            age = now - lv["updated"]
            add("ok" if age < 60 else "warn", f"Posledný live sken pred {age:.0f} s")
        try:
            ver = json.loads(Path("VERSION.json").read_text(encoding="utf-8")).get("commit", "")[:7]
        except (OSError, ValueError, NameError):
            ver = ""
        add("ok", f"Verzia: {ver or 'neznáma'}", "Porovnaj s najnovšou na GitHube (záložka Aktualizácia).")
        eff = st.get("effective") or {}
        if not eff:
            add("warn", "Scanner beží na staršej verzii (bez kontroly nastavení)", "Aktualizuj z GitHubu.")
        else:
            silent = eff.get("silent_books") or []
            add("ok" if {"pinnacle", "orbit", "stake"} <= set(silent) else "warn",
                "Do Telegramu len Tipsport + Bet365" if {"pinnacle", "orbit", "stake"} <= set(silent)
                else "Do Telegramu chodia aj iné stávkovky", "Len do histórie: " + (", ".join(silent) or "nič"))
            books = eff.get("pulsescore_books") or []
            miss = [b for b in ("ps3838", "orbitxch", "stake") if b not in books]
            add("ok" if not miss else "bad", "Pinnacle, Orbit a Stake sa sťahujú" if not miss
                else "Nesťahuje sa: " + ", ".join(miss), "" if not miss else "Nastavenia → Preset: server.")
            mh = eff.get("max_hours_ahead") or 0
            add("ok" if 0 < mh <= 48 else "warn", f"Prematch len zápasy do {mh:g} h" if mh else "Prematch bez časového limitu")
            iv = eff.get("pulsescore_interval")
            add("ok" if iv is not None and iv <= 5 else "warn", f"Tipsport: pauza medzi kolami {iv} s",
                "" if iv is not None and iv <= 5 else "Má byť 2 s – Nastavenia → Preset: server.")
            if "table-tennis" in (eff.get("tipsport_sports") or []):
                add("warn", "Stolný tenis sa stále sťahuje", "Bet365 ho v PulseScore nemá – Preset: server.")
            add("ok" if eff.get("stake_round") == 1 else "warn", f"Vklady zaokrúhlené na {eff.get('stake_round') or 0:g} €")
        # čerstvosť kurzov podľa stávkovky (z posledného skenu)
        # Pinnacle a Stake posielajú čas poslednej ZMENY kurzu (nie stiahnutia) – vyšší vek je u nich normálny
        limits = {"TipsportCZ": 180, "Pinnacle (PS3838)": 1200, "Orbit (Betfair)": 300, "Stake": 1200, "Bet365": None}
        bk = st.get("books") or {}
        for b, lim in limits.items():
            x = bk.get(b)
            name = "Tipsport" if b == "TipsportCZ" else b
            if not x:
                if st.get("books") is not None:
                    add("bad" if b in ("TipsportCZ", "Bet365") else "warn", f"{name}: žiadne kurzy v poslednom skene")
                continue
            med = x.get("age_med")
            if lim is None or med is None:
                add("ok", f"{name}: {x['quotes']} kurzov")
            else:
                add("ok" if med <= lim else "warn", f"{name}: {x['quotes']} kurzov, vek medián {med / 60:.1f} min",
                    "" if med <= lim else f"Čakal by som do {lim / 60:.0f} min – zdroj zaostáva.")
        # odoslané tipy za 24 h
        rows = []
        try:
            with Path("surebets_history.jsonl").open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if r.get("klass") not in (None, "confirmed"):
                        continue      # neisté tipy (D2) sa do kontroly zdravia nerátajú
                    if r.get("sent_at", 0) > now - 86400:
                        rows.append(r)
        except FileNotFoundError:
            pass
        loud = [r for r in rows if not r.get("silent")]
        add("ok" if loud else "warn", f"Tipov do Telegramu za 24 h: {len(loud)} (len server: {len(rows) - len(loud)})")
        silent = set(eff.get("silent_books") or [])
        bad_books = [r for r in loud if r.get("sent_at", 0) > now - 3600 and silent and any(
            any(b in l["bookmaker"].lower() for b in silent) for l in r.get("legs", []))]
        if bad_books:
            add("bad", f"Za hodinu {len(bad_books)} tipov do Telegramu so stávkovkou, ktorá má byť len v histórii",
                f"{bad_books[-1]['home']} – {bad_books[-1]['away']}")
        old365 = [r for r in loud if r.get("sent_at", 0) > now - 3600 and any(
            l["bookmaker"] == "Bet365" and l.get("updated") and r["sent_at"] - l["updated"] > 900 for l in r.get("legs", []))]
        if old365:
            add("bad", f"Za hodinu {len(old365)} tipov so starým Bet365 (> 15 min)")
        far = [r for r in loud if not r.get("live") and eff.get("max_hours_ahead") and r.get("start") and
               datetime.fromisoformat(r["start"]).timestamp() - r["sent_at"] > eff["max_hours_ahead"] * 3600 + 600
               and r["sent_at"] > now - 3600]
        if far:
            add("bad", f"Za hodinu {len(far)} tipov na zápasy ďalej ako {eff['max_hours_ahead']:g} h")
        sums = [r for r in loud[-50:] if r.get("legs") and abs(sum(l.get("stake", 0) for l in r["legs"]) - 100) > 1.5]
        if sums:
            add("warn", f"{len(sums)} z posledných tipov nemá súčet vkladov 100 €", "Pri veľmi malom zisku je to v poriadku.")
        # chyby v logu
        _, out = _run(["journalctl", "-u", SERVICE, "-n", "800", "--no-pager", "-o", "short-iso"])
        lines = out.splitlines()
        errs = [l for l in lines if " ERROR " in l or "Traceback" in l]
        tg = [l for l in lines if "NEodoslala" in l]
        add("ok" if not tg else "bad", "Telegram: správy odchádzajú" if not tg else f"Telegram: {len(tg)} neodoslaných správ")
        add("ok" if len(errs) <= 2 else "warn", f"Chyby v logu (posledných 800 riadkov): {len(errs)}",
            errs[-1][-160:] if errs else "")
        order = {"bad": 0, "warn": 1, "ok": 2}
        return jsonify(checks=sorted(checks, key=lambda c: order[c["level"]]),
                       summary={k: sum(1 for c in checks if c["level"] == k) for k in order})

    _RECV: dict[str, list] = {}

    @app.post("/api/ingest")
    def ingest():
        """Prijme kurzy zachytené Chrome rozšírením (pasívne – to, čo stránka stávkovky sama načítala)."""
        from .providers.extension import book_of, save_capture
        if request.headers.get("X-Gzip") == "1":          # rozšírenie posiela gzip (menej dát na upload)
            import gzip
            try:
                body = json.loads(gzip.decompress(request.get_data()))
            except (OSError, ValueError):
                return jsonify(error="zlý gzip"), 400
        else:
            body = request.get_json(silent=True) or {}
        items = body.get("items") if isinstance(body.get("items"), list) else [body]
        saved = 0
        now = time.time()
        for it in items[:200]:
            if isinstance(it, dict) and save_capture(it):
                saved += 1
                b = book_of(it.get("url") or "")
                if b:
                    _RECV.setdefault(b, []).append(now)
        for b in _RECV:
            _RECV[b] = [t for t in _RECV[b] if now - t < 60]
        return jsonify(ok=True, saved=saved)

    @app.post("/api/extension-heartbeat")
    def extension_heartbeat():
        from .scraper_status import heartbeat
        if not heartbeat(request.get_json(silent=True)):
            return jsonify(error="Neplatný stav"), 400
        return jsonify(ok=True)

    @app.get("/four-twenties-2")
    def four_twenties_story_page():
        # návrh: scrollovací príbeh (SCAN → COMPARE → ALERT); skúšobná adresa vedľa súčasnej stránky
        from pathlib import Path
        return Response((Path(__file__).parent / "site" / "four_twenties_story.html").read_text(encoding="utf-8"), mimetype="text/html")

    @app.get("/four-twenties")
    def four_twenties_page():
        # verejná predajná stránka (statická, bez prístupu k dátam scannera)
        from pathlib import Path
        return Response((Path(__file__).parent / "site" / "four_twenties.html").read_text(encoding="utf-8"), mimetype="text/html")

    @app.get("/kontrola")
    def regression_page():
        from .regression import PAGE
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/regression")
    def regression_report():
        from .regression import report
        return jsonify(report())

    @app.post("/api/regression/baseline")
    def regression_baseline():
        from .regression import set_baseline
        c = str((request.get_json(silent=True) or {}).get("commit", ""))[:12]
        if not c.isalnum():
            return jsonify(ok=False, error="Zlá verzia"), 400
        set_baseline(c)
        return jsonify(ok=True)

    @app.get("/scrapers")
    def scrapers_page():
        from .scraper_page import PAGE
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/scraper-status")
    def scraper_status():
        from .scraper_status import report
        return jsonify(report())

    @app.post("/api/scraper-check")
    def scraper_check():
        from .scraper_status import request_probe
        return jsonify(request_probe())

    @app.get("/api/ingest-verify")
    def ingest_verify():
        """Pre rozšírenie: zápasy, ktoré treba hneď overiť pred odoslaním tipu (Tipsport)."""
        from .providers.extension import mark_verify_poll, pending_verify
        mark_verify_poll()
        return jsonify(pending_verify())

    @app.post("/api/ingest-verify-test")
    def ingest_verify_test():
        """Test overenia z panelu: požiada rozšírenie o zápas Tipsportu (mid) a vráti, či prišiel."""
        from .providers.extension import request_verify
        mid = str((request.get_json(silent=True) or {}).get("mid", ""))
        if not mid.isdigit():
            return jsonify(error="mid?"), 400
        request_verify("tipsport", mid)
        return jsonify(ok=True)

    @app.get("/api/ingest-wanted")
    def ingest_wanted():
        """Pre rozšírenie: ku ktorým zápasom stiahnuť detail (spoločné s Tipsportom/Bet365)."""
        from .providers.extension import ROOT
        f = ROOT / "wanted.json"
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict): data = {}
        except (OSError, ValueError):
            data = {"at": 0, "wanted": {}}
        from .scraper_status import pending_probe, cdp_active
        data['probe'] = pending_probe()
        # 10. 11. 2026: keď beží samostatný Bet365 automat (druhé okno Chrome), automat v rozšírení dostane plán
        # s vypnutým Bet365 a čaká – stránky Bet365 tak nečítajú dvaja naraz. Po vypnutí programu sa do 30 s vráti.
        if request.args.get('source') != 'cdp' and isinstance(data.get('bet365'), dict) and cdp_active():
            data['bet365'] = {**data['bet365'], 'enabled': False, 'standby': 'cd'}
        return jsonify(data)

    @app.get("/api/ingest-files")
    def ingest_files():
        """Rozbor zachytených odpovedí: zoznam (bez key) alebo obsah jednej (key=)."""
        from .providers.extension import BOOKS, ROOT
        book, key = request.args.get("book", ""), request.args.get("key", "")
        if book not in BOOKS:
            return jsonify(error="book?"), 400
        d = ROOT / book
        if key:
            f = d / f"{key}.json"
            if not re.fullmatch(r"[0-9a-f]{20}", key) or not f.exists():
                return jsonify(error="nie je"), 404
            return Response(f.read_text(encoding="utf-8"), mimetype="application/json")
        out = []
        for f in sorted(d.glob("*.json"), key=lambda p: -p.stat().st_mtime):
            try:
                j = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                continue
            data = j.get("data")
            summ = {k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in data.items()} \
                if isinstance(data, dict) else {"list": len(data) if isinstance(data, list) else None}
            out.append({"key": f.stem, "url": j.get("url"), "body": j.get("body"), "ts": j.get("ts"),
                        "bytes": f.stat().st_size, "summary": {k: v for k, v in list(summ.items())[:15]}})
        return jsonify(files=out)

    _PROBE = {"at": 0.0}

    @app.get("/api/probe-nike")
    def probe_nike():
        """Skúška (1 požiadavka, najviac raz za 60 s): zvládne server stiahnuť verejný zoznam Niké sám, bez Chrome?
        Posiela poctivú hlavičku User-Agent (nič nemaskuje), nič neukladá, vráti len stav a veľkosť odpovede."""
        import requests as rq
        import time as _t
        if _t.time() - _PROBE["at"] < 60:
            return jsonify(error="Najviac 1 skúška za minútu"), 429
        _PROBE["at"] = _t.time()
        day = _t.strftime("%Y-%m-%d")
        url = ("https://www.nike.sk/api-gw/nikeone/v1/boxes/search/portal?date=%s&limit=50&live=false&menu=%%2Ffutbal"
               "&minutes&order=&prematch=true&results=false" % day)
        try:
            t0 = _t.time()
            r = rq.get(url, timeout=15, headers={"User-Agent": "surebet-scanner-probe/1.0", "Accept": "application/json"})
            body = r.text
            out = {"status": r.status_code, "bytes": len(body), "seconds": round(_t.time() - t0, 2),
                   "server": r.headers.get("server", ""), "json": body[:1].strip() in "{[",
                   "events": body.count('"sportEventId"'), "head": body[:160].replace("\n", " ")}
        except Exception as e:  # noqa: BLE001
            out = {"error": type(e).__name__ + ": " + str(e)[:200]}
        return jsonify(out)

    @app.get("/api/debug-ps")
    def debug_ps():
        """Diagnostika trhov PulseScore (1 request): aké trhy dáva Tipsport/Bet365 pre šport.
        api=tipsport|bet365, path=/tennis/leagues (bez limitu strán), voliteľne page."""
        import requests as rq
        from collections import Counter
        api, path = request.args.get("api", ""), request.args.get("path", "")
        base = {"tipsport": "https://api.pulsescore.net/api/tipsport",
                "bet365": "https://api.pulsescore.net/api/v2/bet365",
                "bet365v3": "https://api.pulsescore.net/api/v3/bet365"}.get(api)
        if not base and api in ("fortuna-sk", "doxxbet-sk", "nike-sk", "chance", "ps3838", "stake", "cloudbet"):
            base = "https://api.pulsescore.net/api/" + api       # 10. 11.: vzorka trhov (názvy, typy) pre ďalšie stávkovky
        if not base or not re.fullmatch(r"/[a-z0-9\-/]+", path):
            return jsonify(error="api/path?"), 400
        key = envfile.read().get("PULSESCORE_KEY", "")
        params = {"page": request.args.get("page", 1, type=int), "limit": 30} if api == "tipsport" else {}
        if api in ("fortuna-sk", "doxxbet-sk", "nike-sk", "chance", "ps3838", "stake", "cloudbet"):
            params = {"page": request.args.get("page", 1, type=int), "limit": min(request.args.get("limit", 5, type=int), 30)}
        if api == "bet365v3" and request.args.get("limit"):
            params = {"page": request.args.get("page", 1, type=int), "limit": request.args.get("limit", 2, type=int)}
        r = rq.get(base + path, params=params, headers={"X-Secret": key, "Accept": "application/json"}, timeout=120)
        if r.status_code != 200:
            return jsonify(status=r.status_code, text=r.text[:300])
        data = r.json()
        if request.args.get("raw"):          # surový začiatok odpovede (štruktúra v3: časy, trhy)
            return jsonify(status=200, headers={k: v for k, v in r.headers.items() if k.lower().startswith(("x-", "ratelimit", "retry"))},
                           raw=json.dumps(data, ensure_ascii=False)[:int(request.args.get("raw", 6000))])
        markets, events, samples = Counter(), [], []

        def walk(o, depth=0):
            if depth > 8:
                return
            if isinstance(o, dict):
                qq = request.args.get("q")
                if qq and "home" in o and "away" in o and len(samples) < 3 and re.search(qq, f"{o.get('home')} {o.get('away')}", re.I):
                    samples.append(o)       # celý zápas podľa mena (diagnostika strán, napr. Cloudbet)
                if "home" in o and "away" in o and len(events) < 400:
                    events.append({k: o.get(k) for k in ("home", "away", "startTime", "bc", "fi", "league",
                                                         "eventId", "live")})
                if "canonicalMarket" in o:
                    markets[f"{o.get('canonicalMarket')} | {o.get('period')} | {o.get('rawName')}"] += 1
                    fnd = request.args.get("find")
                    if fnd and len(samples) < 4 and re.search(fnd, f"{o.get('canonicalMarket')} {o.get('rawName')}", re.I):
                        samples.append({k: o.get(k) for k in ("canonicalMarket", "period", "rawName", "line", "selections")})
                if "mg" in o and isinstance(o["mg"], list):
                    for mg in o["mg"]:
                        cols = [m.get("name") for m in mg.get("ma", [])][:6]
                        markets[f"{mg.get('name')} | {cols}"] += 1
                        if mg.get("name") == request.args.get("mg") and len(samples) < 2:
                            samples.append(mg)
                for v in o.values():
                    walk(v, depth + 1)
            elif isinstance(o, list):
                for v in o:
                    walk(v, depth + 1)
        walk(data)
        return jsonify(markets=markets.most_common(80), events=events[:400], n_events=len(events), samples=samples,
                       top=list(data.keys())[:20] if isinstance(data, dict) else None)

    @app.get("/api/profile")
    def scan_profile():
        f = Path("scan_profile.txt")
        return Response(f.read_text(encoding="utf-8") if f.exists() else "zatiaľ nie je", mimetype="text/plain")

    @app.get("/api/ingest-ws")
    def ingest_ws():
        """Posledné zachytené živé správy (na rozbor formátu)."""
        from .providers.extension import BOOKS, ws_sample
        book = request.args.get("book", "")
        if book not in BOOKS:
            return jsonify(error="book?"), 400
        return jsonify(frames=ws_sample(book, min(request.args.get("n", 200, type=int) or 200, 2000)))

    @app.get("/api/ingest-info")
    def ingest_info():
        """Token a adresa pre nastavenie rozšírenia; token sa vytvorí pri prvom otvorení."""
        from .providers.extension import status as ext_status
        tok = envfile.read().get("INGEST_TOKEN")
        if not tok:
            tok = secrets.token_urlsafe(24)
            envfile.write({"INGEST_TOKEN": tok})
        now = time.time()
        rate = {b: round(len([t for t in ts if now - t < 60]) / 60, 2) for b, ts in _RECV.items()}
        return jsonify(token=tok, server=request.host_url.rstrip("/"), status=ext_status(), per_sec=rate)

    @app.get("/api/log")
    def get_log():
        n = min(request.args.get("n", 200, type=int) or 200, 2000)
        _, out = _run(["journalctl", "-u", SERVICE, "-n", str(n), "--no-pager", "-o", "short-iso"])
        return jsonify(lines=out.splitlines())

    @app.get("/api/blocked")
    def blocked_stats():
        """Súhrny zastavených tipov (každých 10 min) – prečo nechodia surebety."""
        path = Path("blocked_stats.jsonl")
        if not path.exists():
            return jsonify(rows=[])
        lines = path.read_text(encoding="utf-8").splitlines()[-min(request.args.get("n", 50, type=int) or 50, 500):]
        return jsonify(rows=[json.loads(x) for x in lines if x.strip()])

    @app.get("/api/hybrid-shadow")
    def hybrid_shadow_report():
        """Hybrid v tieni: koľko surebetov by našiel navyše/menej a aký je vek kurzov (HYBRID_SHADOW=1)."""
        from .hybrid_shadow import summary
        return jsonify(summary(hours=request.args.get("hours", 6, type=float) or 6))

    @app.get("/api/research")
    def research():
        path = Path("live_research.jsonl").resolve()
        if not path.exists():
            return jsonify(error="Zatiaľ žiadne live dáta – počkaj, kým budú bežať live zápasy."), 404
        return send_file(path, as_attachment=True, download_name="live_research.jsonl", mimetype="text/plain")

    @app.get("/api/research-report")
    def research_report():
        from .live_analysis import report
        try:
            return jsonify(text=report("live_research.jsonl"))
        except Exception as e:  # noqa: BLE001
            return jsonify(text=f"Analýza zlyhala: {e}")

    @app.get("/api/tips-report")
    def tips_report():
        from .tracker import report
        try:
            return jsonify(text=report("tips_tracking.jsonl"))
        except Exception as e:  # noqa: BLE001
            return jsonify(text=f"Vyhodnotenie zlyhalo: {e}")

    @app.get("/api/tips")
    def tips_file():
        path = Path("tips_tracking.jsonl").resolve()
        if not path.exists():
            return jsonify(error="Zatiaľ žiadne vyhodnotené tipy."), 404
        return send_file(path, as_attachment=True, download_name="tips_tracking.jsonl", mimetype="text/plain")

    @app.get("/api/history")
    def history():
        limit = min(request.args.get("limit", 300, type=int) or 300, 5000)
        path = Path("surebets_history.jsonl")
        rows = []
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                lines = fh.readlines()[-limit:]
            for line in reversed(lines):
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        from .tracker import load as load_tips
        tips: dict[tuple, list] = {}
        for t in load_tips("tips_tracking.jsonl"):
            key = t.get("key") or (t.get("home"), t.get("away"), t.get("market"))
            tips.setdefault((bool(t.get("live")), key), []).append(t)
        for r in rows:
            r.update(identity_verified_at_scan=r.get("identity_verified") is True,
                     identity_verified=False, actionable=False)
            key = r.get("key")
            if not key or not key.startswith("ver:"):
                key = (r.get("home"), r.get("away"), r.get("market"))
            cands = [t for t in tips.get((bool(r.get("live")), key), [])
                     if abs(t["sent_at"] - r.get("sent_at", 0)) < 15]
            if len(cands) == 1:
                t = cands[0]
                r["life"], r["life_reason"], r["life_alive"] = t["life"], t["reason"], t.get("alive_end")
        return jsonify(rows=rows)

    @app.post("/api/service/<action>")
    def service(action):
        if action not in ("start", "stop", "restart"):
            return jsonify(error="Neznáma akcia"), 400
        code, out = _run(["systemctl", action, SERVICE], timeout=60)
        return jsonify(ok=code == 0, output=out, service=service_state())

    def _default(k: str) -> str:
        from . import config
        v = getattr(config, k, "")
        if k == "GITHUB_BRANCH":
            return "main"
        if k in ("LIVE_ENABLED", "TIPSPORT_SK_LIVE") or isinstance(v, bool):
            return "1" if getattr(config, k, True) else "0"
        if isinstance(v, dict):                # INGEST_REMOTE: kľúč=adresa
            return ",".join(f"{a}={b}" for a, b in v.items())
        return ",".join(map(str, v)) if isinstance(v, (list, tuple)) else str(v)

    @app.get("/api/settings")
    def get_settings():
        env = envfile.read()
        return jsonify(
            settings=[{"key": k, "label": l, "type": t, "value": env.get(k) or _default(k)}
                      for k, (l, t) in SETTINGS.items()],
            secrets=[{"key": k, "label": l, "masked": _mask(env.get(k, ""))} for k, l in SECRETS.items()],
            providers=PROVIDER_CHOICES, book_choices=BOOK_CHOICES)

    @app.post("/api/settings")
    def save_settings():
        data = request.get_json(force=True) or {}
        values = {}
        for k, v in (data.get("settings") or {}).items():
            if k not in SETTINGS:
                return jsonify(error=f"Nepovolené: {k}"), 400
            kind = SETTINGS[k][1]
            v = str(v).strip()
            if kind == "number":
                if not v:
                    continue          # prázdne pole = nemeniť
                try:
                    number = float(v)
                except ValueError:
                    return jsonify(error=f"{SETTINGS[k][0]}: musí byť číslo"), 400
                if k == "FORTUNA_PREMATCH_MAX_RPS":
                    from .ingestion.transport.rate import MIN_RATE

                    if not MIN_RATE <= number <= 10:
                        return jsonify(error=f"{k}: rozsah {MIN_RATE}–10 req/s"), 400
            if kind == "int":
                if not v:
                    continue
                if not (v.isascii() and v.isdigit()):    # config číta int(); 1.0 by zastavilo štart skenera
                    return jsonify(error=f"{SETTINGS[k][0]}: musí byť celé nezáporné číslo"), 400
            if kind == "list":
                v = ",".join(x.strip() for x in v.replace("\r", "").split("\n") if x.strip())
            values[k] = v
        for k, v in (data.get("secrets") or {}).items():
            if k in SECRETS and str(v).strip():
                values[k] = str(v).strip()
        envfile.write(values)
        if data.get("restart", True):
            _run(["systemctl", "restart", SERVICE], timeout=60)
        return jsonify(ok=True, changed=sorted(values), service=service_state())

    @app.post("/api/preset/<name>")
    def preset(name):
        code, out = _run([sys.executable, "-m", "surebet.preset", name])
        if code == 0:
            _run(["systemctl", "restart", SERVICE], timeout=60)
        return jsonify(ok=code == 0, output=out)

    @app.post("/api/telegram-chats")
    def telegram_chats():
        """Zistí ID kanálov/skupín, kde sú boti (z posledných správ, ktoré videli)."""
        import requests
        env = envfile.read()
        found = []
        for name, tok in (("prematch bot", env.get("TELEGRAM_TOKEN")), ("LIVE bot", env.get("TELEGRAM_LIVE_TOKEN"))):
            if not tok:
                continue
            try:
                r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=15,
                                 params={"allowed_updates": '["message","channel_post","my_chat_member"]'})
                for u in r.json().get("result", []):
                    for key in ("channel_post", "message", "my_chat_member"):
                        chat = (u.get(key) or {}).get("chat")
                        if chat and chat.get("type") in ("channel", "supergroup", "group", "private"):
                            label = (f"skupina/kanál „{chat.get('title')}“" if chat.get("type") != "private"
                                     else f"súkromný chat ({chat.get('first_name') or chat.get('username') or 'ty'})")
                            item = f"{name}: {label} → {chat['id']}"
                            if item not in found:
                                found.append(item)
            except requests.RequestException as e:
                found.append(f"{name}: {e}")
        if not found:
            return jsonify(output="Žiadny kanál nenájdený. Pridaj bota do kanála ako administrátora, "
                                  "napíš do kanála správu a skús znova.")
        return jsonify(output=" · ".join(found))

    @app.post("/api/telegram-test")
    def telegram_test():
        env = envfile.read()
        tok, chat = env.get("TELEGRAM_TOKEN"), env.get("TELEGRAM_CHAT_ID")
        if not tok or not chat:
            return jsonify(ok=False, output="Telegram nie je nastavený.")
        import requests
        bots = [("prematch", tok, chat)]
        if env.get("TELEGRAM_LIVE_TOKEN"):
            bots.append(("LIVE", env["TELEGRAM_LIVE_TOKEN"], env.get("TELEGRAM_LIVE_CHAT_ID") or chat))
        out, all_ok = [], True
        for name, t, c in bots:
            try:
                r = requests.post(f"https://api.telegram.org/bot{t}/sendMessage", timeout=15,
                                  json={"chat_id": c, "text": f"✅ Test z ovládacieho panelu – {name} notifikácie fungujú."})
                ok = bool(r.ok and r.json().get("ok"))
                hint = " (napíš najprv tomuto botovi /start)" if not ok and "chat not found" in r.text else ""
                out.append(f"{name}: " + ("odoslané" if ok else r.text[:150] + hint))
            except requests.RequestException as e:
                ok = False
                out.append(f"{name}: {e}")
            all_ok = all_ok and ok
        return jsonify(ok=all_ok, output=" · ".join(out))

    @app.post("/api/guide-pin")
    def guide_pin():
        """Pošle návod do kanála s tipmi a pripne ho (opakovane: len prepíše tú istú správu)."""
        from . import config as cfg, guide
        env = envfile.read()
        cfg.TELEGRAM_TOKEN = env.get("TELEGRAM_TOKEN") or cfg.TELEGRAM_TOKEN
        cfg.TELEGRAM_CHAT_ID = env.get("TELEGRAM_CHAT_ID") or cfg.TELEGRAM_CHAT_ID
        cfg.GUIDE_URL = env.get("GUIDE_URL", "")     # prázdne = bez odkazu
        out = guide.publish()
        return jsonify(ok=out.startswith("Návod"), output=out)

    @app.get("/api/message-exists")
    def message_exists():
        """Existuje správa bota v kanáli s tipmi? ?mid=340"""
        from . import config as cfg, guide
        env = envfile.read()
        cfg.TELEGRAM_TOKEN = env.get("TELEGRAM_TOKEN") or cfg.TELEGRAM_TOKEN
        cfg.TELEGRAM_CHAT_ID = env.get("TELEGRAM_CHAT_ID") or cfg.TELEGRAM_CHAT_ID
        mid = request.args.get("mid", type=int)
        if not mid:
            return jsonify(error="mid?"), 400
        return jsonify(output=guide.message_exists(mid))

    def _info_cfg():
        from . import config as cfg
        env = envfile.read()
        cfg.TELEGRAM_TOKEN = env.get("TELEGRAM_TOKEN") or cfg.TELEGRAM_TOKEN
        cfg.TELEGRAM_CHAT_ID = env.get("TELEGRAM_CHAT_ID") or cfg.TELEGRAM_CHAT_ID
        cfg.TELEGRAM_INFO_CHAT_ID = env.get("TELEGRAM_INFO_CHAT_ID", cfg.TELEGRAM_INFO_CHAT_ID)
        cfg.GUIDE_URL = env.get("GUIDE_URL", "")
        return cfg

    @app.post("/api/info-guide")
    def info_guide():
        """Návod presunúť do uvítacieho kanála: tam pripnúť, v kanáli s tipmi odopnúť (správu nemaže)."""
        from . import guide
        cfg = _info_cfg()
        if not cfg.TELEGRAM_INFO_CHAT_ID:
            return jsonify(ok=False, output="Najprv nastav uvítací kanál (TELEGRAM_INFO_CHAT_ID).")
        a = guide.publish(cfg.TELEGRAM_INFO_CHAT_ID)
        b = guide.unpin(cfg.TELEGRAM_CHAT_ID, "guide")
        return jsonify(ok=a.startswith("Návod"), output=f"Uvítací kanál: {a} · Kanál s tipmi: {b}")

    @app.post("/api/info-stats")
    def info_stats():
        """Denný prehľad hneď (na skúšku): ?send=1 pošle do uvítacieho kanála, inak len ukáže text."""
        from . import info_channel
        _info_cfg()
        t = info_channel.stats_text()
        if request.args.get("send") == "1":
            return jsonify(output=info_channel.post(t), text=t)
        return jsonify(output="náhľad", text=t)

    @app.post("/api/info-post")
    def info_post():
        """Oznámenie ({"text": …}) alebo uvítací príspevok ({"text": …, "welcome": true}) do uvítacieho kanála."""
        from . import info_channel
        _info_cfg()
        data = request.get_json(force=True) or {}
        t = str(data.get("text") or "").strip()
        if not t:
            return jsonify(ok=False, output="Prázdny text."), 400
        out = info_channel.welcome(t) if data.get("welcome") else info_channel.post(t)
        return jsonify(ok=not out.startswith(("Odoslanie zlyhalo", "Uvítací kanál nie", "Telegram")), output=out)

    @app.post("/api/info-pin")
    def info_pin():
        """Pripne správu v uvítacom kanáli: {"mid": 5}."""
        from . import info_channel
        _info_cfg()
        mid = (request.get_json(force=True) or {}).get("mid")
        if not str(mid or "").isdigit():
            return jsonify(ok=False, output="mid?"), 400
        out = info_channel.pin(int(mid))
        return jsonify(ok=out.startswith("Pripnuté"), output=out)

    @app.get("/api/guide-check")
    def guide_check():
        """Je pripnutá správa v kanáli aktuálny návod?"""
        from . import config as cfg, guide
        env = envfile.read()
        cfg.TELEGRAM_TOKEN = env.get("TELEGRAM_TOKEN") or cfg.TELEGRAM_TOKEN
        cfg.TELEGRAM_CHAT_ID = env.get("TELEGRAM_CHAT_ID") or cfg.TELEGRAM_CHAT_ID
        cfg.GUIDE_URL = env.get("GUIDE_URL", "")     # prázdne = bez odkazu
        out = guide.check()
        return jsonify(ok=out.startswith("✅"), output=out)

    @app.post("/api/alert-test")
    def alert_test():
        """Skúšobné upozornenie zberačov – ide tam, kam skutočné (ALERT_CHAT_IDS, súkromne)."""
        from . import alerts, config as cfg
        ids = [x.strip() for x in (envfile.read().get("ALERT_CHAT_IDS") or "").split(",") if x.strip()]
        if not ids:
            return jsonify(ok=False, output="ALERT_CHAT_IDS nie je nastavené.")
        cfg.ALERT_CHAT_IDS, cfg.TELEGRAM_TOKEN = ids, envfile.read().get("TELEGRAM_TOKEN") or cfg.TELEGRAM_TOKEN
        res = alerts.deliver_report(alerts.status_report())
        return jsonify(ok=all(res.values()), output=" · ".join(f"{k}: {'odoslané' if v else 'NEodoslané'}" for k, v in res.items()))

    @app.post("/api/telegram-test-tip")
    def telegram_test_tip():
        """Pošle testovací surebet (🧪 TEST) do Telegramu – na skúšku tlačidiel kalkulačky."""
        if request.headers.get("X-Panel") != "1":
            return jsonify(ok=False, output="Chýba X-Panel."), 403
        code, out = _run([sys.executable, "-m", "surebet.test_tip"], timeout=40)
        return jsonify(ok=code == 0, output=out.strip()[-300:])

    @app.post("/api/update")
    def update():
        f = request.files.get("file")
        if not f or not f.filename.lower().endswith(".zip"):
            return jsonify(error="Nahraj súbor .zip"), 400
        return apply_zip(f.read(), version_label=f"zip {f.filename}")

    @app.post("/api/update-github")
    def update_github():
        env = envfile.read()
        repo, token = env.get("GITHUB_REPO", ""), env.get("GITHUB_TOKEN", "")
        branch = env.get("GITHUB_BRANCH") or "main"
        if not repo or not token:
            return jsonify(error="Vyplň v Nastaveniach GitHub repozitár a GitHub token."), 400
        import requests
        try:
            r = requests.get(f"https://api.github.com/repos/{repo}/zipball/{branch}", timeout=60,
                             headers={"Authorization": f"Bearer {token}",
                                      "Accept": "application/vnd.github+json"})
        except requests.RequestException as e:
            return jsonify(error=f"GitHub nedostupný: {e}"), 502
        if r.status_code != 200:
            hint = {401: "neplatný token", 403: "token nemá prístup", 404: "repozitár/vetva neexistuje alebo token nemá prístup"}
            return jsonify(error=f"GitHub {r.status_code}: {hint.get(r.status_code, r.text[:150])}"), 502
        return apply_zip(r.content, version_label=f"{repo}@{branch}")

    @app.get("/surebety")
    def seen_page():
        from .seen import PAGE
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/seen")
    def seen_report():
        """Všetky nájdené prematch surebety (aj neodoslané): hours=24, min=3 (zisk %), dur=0 (trvanie s), limit=100."""
        from .seen import load, summary
        a = request.args
        return jsonify(summary(load(), hours=a.get("hours", 24, type=float) or 24, min_profit=a.get("min", 0, type=float) or 0,
                               min_dur=a.get("dur", 0, type=float) or 0, limit=min(a.get("limit", 100, type=int) or 100, 1000)))

    @app.get("/api/crypto-report")
    def crypto_report():
        """🪙 KRYPTO backtest – kombinácie stávkoviek so surebetmi (min=X: len trvajúce aspoň X s)."""
        from .crypto_backtest import load, report, summary
        since = float(request.args.get("since", 0) or 0)       # len surebety od času X (napr. od nasadenia opravy)
        rows = [r for r in load() if r.get("first", 0) >= since]
        md = float(request.args.get("min", 0) or 0)
        return jsonify(text=report(rows, md), summary=summary(rows, md))

    @app.get("/backtest")
    def backtest_page():
        from .backtest_runner import PAGE
        return Response(PAGE, mimetype="text/html")

    @app.post("/api/backtest")
    def backtest_start():
        """Backtest vetvy na serveri (prehratie záznamu dát kódom vetvy) – bot ostáva na main."""
        from .backtest_runner import start
        d = request.get_json(force=True) or {}
        try:
            err = start(str(d.get("branch") or "main"), float(d.get("min", 3)),
                        float(d["max"]) if d.get("max") else None, float(d.get("min_duration", 0)))
        except (TypeError, ValueError):
            err = "Čísla musia byť čísla."
        return (jsonify(error=err), 400) if err else jsonify(ok=True)

    @app.get("/api/backtest")
    def backtest_results():
        from . import tap
        from .backtest_runner import results
        return jsonify(results=results(), tap=tap.listing())

    @app.get("/api/tap-markets")
    def tap_markets():
        """Názvy a typy trhov z najnovšieho záznamu dát (bez požiadavky na PulseScore): book=fortuna-sk, find=regex (vzorky)."""
        import gzip as _gz
        from collections import Counter
        book = request.args.get("book", "")
        if not re.fullmatch(r"[a-z0-9\-]+", book):
            return jsonify(error="book?"), 400
        files = sorted((Path("tap") / book).glob("*.json.gz"))
        if not files:
            return jsonify(error="zatiaľ žiadny záznam", book=book)
        with _gz.open(files[-1], "rt", encoding="utf-8") as fh:
            rec = json.load(fh)
        fnd, cnt, samples, nev = request.args.get("find"), Counter(), [], 0

        def walk(o, depth=0):
            nonlocal nev
            if depth > 9:
                return
            if isinstance(o, dict):
                if "home" in o and "away" in o:
                    nev += 1
                if "canonicalMarket" in o:
                    label = f"{o.get('canonicalMarket')} | {o.get('period')} | {o.get('rawName')}"
                    cnt[label] += 1
                    if fnd and len(samples) < 6 and re.search(fnd, label, re.I):
                        samples.append({k: o.get(k) for k in ("canonicalMarket", "period", "rawName", "line", "selections")})
                for v in o.values():
                    walk(v, depth + 1)
            elif isinstance(o, list):
                for v in o:
                    walk(v, depth + 1)
        walk(rec.get("pages"))
        top = int(request.args.get("top", 120) or 120)
        return jsonify(file=files[-1].name, at=rec.get("at"), events=nev, kinds=len(cnt), markets=cnt.most_common(top), samples=samples)

    @app.get("/api/tap")
    def tap_list():
        """Záznam dát na backtest: koľko súborov a MB má každá stávkovka."""
        from . import config, tap
        return jsonify(books=tap.listing(), every_sec=config.TAP_EVERY_SEC, keep_hours=config.TAP_KEEP_HOURS)

    @app.get("/api/tap.zip")
    def tap_zip():
        """Stiahnuť záznam posledných X hodín (?hours=6) na prehratie: python -m surebet.replay tap.zip"""
        from . import tap
        hours = float(request.args.get("hours", 6) or 6)
        books = [b for b in (request.args.get("books") or "").split(",") if b] or None
        data = tap.zip_bytes(hours, books)
        return Response(data, mimetype="application/zip",
                        headers={"Content-Disposition": f"attachment; filename=tap-{int(time.time())}.zip"})

    # ---------- revízie párovania (WP2.B2, plán 8.7): register, panel nikdy nemigruje ----------

    def _panel_store():
        """Register otvorený z panelu (panel=True): nijaké migrácie, len krátke zápisy
        override/review_item. Cache spojku pre požiadavky; zdravie sa nereštartuje."""
        st = getattr(_panel_store, "_st", None)
        if st is None:
            from .match_store import MatchStore
            st = _panel_store._st = MatchStore(panel=True)
        return st

    @app.get("/api/review")
    def review_view():
        """Otvorené revízie s dôkazmi (tier, súťaž, rozdiel začiatku, ID, konzistencia kurzov),
        história vrátane verdiktov + možnosti zrušenia, zdravie registra."""
        st = _panel_store()
        open_rows = [_review_row(r) for r in st.open_reviews()]
        return jsonify(open=open_rows, history=_history_rows(st), health=st.status())

    @app.post("/api/review/<int:rid>/resolve")
    def review_resolve(rid):
        """Verdikt z panelu (prihlásený používateľ = anonymný autor 'panel'): confirm,
        confirm_swapped, reject. Idempotentné – dva kliky napíšu jeden override."""
        from . import review as _review
        st = _panel_store()
        data = request.get_json(force=True) or {}   # X-Panel hlavičku si stráži guard
        verdict = {"confirm": "same", "confirm_swapped": "same_swapped", "reject": "different"}.get(str(data.get("verdict") or ""))
        if not verdict:
            return jsonify(ok=False, error="Neznámy verdikt."), 400
        res = _review.apply_verdict(st, rid, verdict, author="panel",
                                    reason=str(data.get("reason") or "")[:200], resolver="panel")
        if res == "error":
            return jsonify(ok=False, error="Verdikt sa nepodarilo zapísať."), 500
        return jsonify(ok=True, already=res == "gone")

    @app.post("/api/review/override/revoke")
    def review_revoke():
        """Zrušenie verdiktu (override) – pár sa v ďalšom cyklu znova otvára (plán 8.6)."""
        st = _panel_store()
        data = request.get_json(force=True) or {}
        key = str(data.get("pair_key") or "").strip()
        if "|" not in key or len(key) > 500:
            return jsonify(ok=False, error="pair_key?"), 400
        try:
            ok = st.revoke_override("pair", key, author="panel")
        except Exception:  # noqa: BLE001 – zrkadlo/stateless: revoke prebehne tam
            return jsonify(ok=False, error="Zrušenie sa nepodarilo."), 500
        return jsonify(ok=ok, revoked=bool(ok))

    @app.get("/api/diagnostics")
    def diagnostics():
        """D2 diagnostika (8.7): DISTINCT podľa veto, AMBIGUOUS podľa dôvodu, INVALID podľa
        dôvodu, objem neistých príležitostí podľa športu a páru stávkoviek."""
        def load(name):
            try:
                return json.loads(Path(name).read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                return {}
        out = {"distinct": {}, "ambiguous": {}, "invalid": {}, "provisional": {}}
        for name in ("state.json", "live_state.json"):
            s = load(name)
            ic = s.get("invalid_counts") or {}
            for k, v in ic.items():
                if k.startswith("ambiguous"):
                    out["ambiguous"][k] = out["ambiguous"].get(k, 0) + v
                else:
                    out["distinct"][k] = out["distinct"].get(k, 0) + v
        s = load("state.json")
        for k, v in (s.get("invalid_counts") or {}).items():
            out["invalid"][k] = out["invalid"].get(k, 0) + v
        for name in ("state.json", "live_state.json"):
            for p in (load(name).get("provisional") or []):
                key = f"{p.get('sport', '?')} · {' × '.join(sorted({(l.get('bookmaker') or '?') for l in (p.get('legs') or [])}))}"
                out["provisional"][key] = out["provisional"].get(key, 0) + 1
        return jsonify(out)

    def _history_rows(st, limit=100):
        rows = []
        for r in st.review_history(limit):
            rows.append({"id": r["id"], "pair_key": r["pair_key"],
                         "status": r["status"], "reasons": (r["reasons"] or "").split("|"),
                         "resolver": r["resolver"],
                         "resolved_at": r["resolved_at"], "opened_at": r["opened_at"],
                         "verdict": r.get("override_verdict"),
                         "author": r.get("override_author"),
                         "revoked": bool(r.get("override_revoked_at"))})
        return rows

    def _review_row(r):
        """Otvorená revízia s dôkazmi – všetok text od stávkoviek ESKAPOVANÝ na klientovi (esc())."""
        evid = r.get("evidence") or {}
        srcs = evid.get("sources") or {}
        evs = [{"id": k, "home": (v or {}).get("home"), "away": (v or {}).get("away"),
                "league": (v or {}).get("league"), "start": (v or {}).get("start"),
                "book": (v or {}).get("book"), "live": (v or {}).get("live")}
               for k, v in sorted(srcs.items())]
        return {"id": r["id"], "pair_key": r["pair_key"], "reasons": (r["reasons"] or "").split("|"),
                "opened_at": r["opened_at"], "evidence": {k: v for k, v in evid.items() if k != "sources"},
                "sources": evs, "opp": r.get("opp") or {}}

    @app.get("/api/version")
    def version():
        try:
            return jsonify(json.loads(Path("VERSION.json").read_text(encoding="utf-8")))
        except (FileNotFoundError, json.JSONDecodeError):
            return jsonify({})

    def apply_zip(data: bytes, version_label: str):
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            return jsonify(error="Poškodený zip"), 400
        names = [i.filename.replace("\\", "/") for i in zf.infolist()]
        # GitHub zip má všetko v jednom priečinku (napr. owner-repo-abc123/) -> odstrániť
        prefix = ""
        tops = {n.split("/", 1)[0] for n in names if n}
        if len(tops) == 1 and next(iter(tops)) not in UPDATE_ALLOWED_TOP:
            prefix = next(iter(tops)) + "/"
        commit = prefix.rstrip("/").rsplit("-", 1)[-1] if prefix else ""
        written, skipped = [], []
        old_req = Path("requirements.txt").read_text() if Path("requirements.txt").exists() else ""
        for info, name in zip(zf.infolist(), names):
            if prefix:
                if not name.startswith(prefix):
                    skipped.append(name)
                    continue
                name = name[len(prefix):]
            parts = [p for p in name.split("/") if p]
            if (not parts or name.startswith("/") or ".." in parts or parts[0] not in UPDATE_ALLOWED_TOP
                    or parts[-1] == ".env" or "__pycache__" in parts):
                if parts:
                    skipped.append(name)
                continue
            target = ROOT.joinpath(*parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            written.append(name)
        if not any(w.startswith("surebet/") for w in written):
            return jsonify(error="Zip neobsahuje priečinok surebet/ – je to správny súbor?"), 400
        Path("VERSION.json").write_text(json.dumps({"source": version_label, "commit": commit,
                                                    "updated": time.time()}), encoding="utf-8")
        msg = [f"Aktualizovaných súborov: {len(written)}" + (f" (commit {commit[:7]})" if commit else "")]
        if Path("requirements.txt").exists() and Path("requirements.txt").read_text() != old_req:
            code, out = _run([sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"], timeout=300)
            msg.append("Knižnice doinštalované." if code == 0 else f"Chyba pip: {out[-300:]}")
        _restart_later(SERVICE, WEB_SERVICE)
        msg.append("Scanner aj panel sa reštartujú – obnov stránku o pár sekúnd.")
        return jsonify(ok=True, output="\n".join(msg), skipped=skipped[:20])

    return app


# ---------------------------------------------------------------- HTML

BASE_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#16181d;--muted:#667085;--line:#e4e7ec;--accent:#2563eb;
--ok:#15803d;--okbg:#dcfce7;--bad:#b42318;--badbg:#fee4e2;--warn:#b54708;--warnbg:#fef0c7}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--text:#e6e8ec;--muted:#98a2b3;
--line:#2a2f3a;--accent:#5b8def;--ok:#4ade80;--okbg:#12301c;--bad:#f97066;--badbg:#3a1614;--warn:#fdb022;--warnbg:#3a2a0b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
button,input,textarea,select{font:inherit}
.btn{border:1px solid var(--line);background:var(--card);color:var(--text);padding:8px 14px;border-radius:8px;cursor:pointer}
.btn:hover{border-color:var(--accent)}.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.danger{color:var(--bad)}.btn:disabled{opacity:.5;cursor:wait}
input,textarea,select{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--text)}
"""

LOGIN_HTML = """<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Surebet panel</title>
<style>""" + BASE_CSS + """
.box{max-width:340px;margin:18vh auto;padding:28px;background:var(--card);border:1px solid var(--line);border-radius:14px}
h1{font-size:20px;margin:0 0 18px}.err{color:var(--bad);margin:10px 0 0;min-height:1em}</style></head>
<body><form class="box" method="post"><h1>💰 Surebet panel</h1>
<input type="password" name="password" placeholder="Heslo" autofocus autocomplete="current-password">
<p class="err">{{ERR}}</p><button class="btn primary" style="width:100%">Prihlásiť</button></form></body></html>"""

APP_HTML = """<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Surebet panel</title>
<style>""" + BASE_CSS + """
header{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--line)}
.bar{max-width:1100px;margin:0 auto;padding:10px 16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.bar h1{font-size:17px;margin:0 8px 0 0}
nav{display:flex;gap:4px;overflow-x:auto}nav button{border:0;background:none;color:var(--muted);padding:8px 10px;border-radius:8px;cursor:pointer;white-space:nowrap}
nav button.on{background:var(--bg);color:var(--text);font-weight:600}
main{max-width:1100px;margin:0 auto;padding:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.k{color:var(--muted);font-size:13px}.v{font-size:24px;font-weight:650;margin-top:4px}
.pill{display:inline-block;padding:3px 10px;border-radius:99px;font-size:13px;font-weight:600}
.pill.ok{background:var(--okbg);color:var(--ok)}.pill.bad{background:var(--badbg);color:var(--bad)}.pill.warn{background:var(--warnbg);color:var(--warn)}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
h2{font-size:16px;margin:22px 0 10px}
.sb{display:grid;gap:10px}.sbc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.sbh{display:flex;justify-content:space-between;gap:10px;align-items:baseline;flex-wrap:wrap}
.sbh b{font-size:15px}.profit{font-weight:700;font-size:18px;color:var(--ok)}.profit.hi{color:var(--warn)}
.meta{color:var(--muted);font-size:13px}
.legs{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;margin-top:8px}
.leg{border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:14px}
.leg .bk{font-weight:600}.leg .px{font-variant-numeric:tabular-nums}
pre{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;overflow:auto;
font:12px/1.5 ui-monospace,Menlo,monospace;max-height:70vh;white-space:pre-wrap;word-break:break-word}
.form{display:grid;gap:14px}.form label{display:grid;gap:5px;font-size:14px}.form .lbl{color:var(--muted)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}
textarea{min-height:140px;font:13px/1.4 ui-monospace,Menlo,monospace}
.chk{display:flex;gap:14px;flex-wrap:wrap}.chk label{display:flex;gap:6px;align-items:center}.chk input{width:auto}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);background:var(--text);color:var(--bg);
padding:10px 16px;border-radius:10px;font-size:14px;display:none;max-width:90vw;white-space:pre-wrap;z-index:9}
.empty{color:var(--muted);padding:20px;text-align:center}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:8px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--muted);font-weight:500}td.num{text-align:right;font-variant-numeric:tabular-nums}
.tw{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:12px}
</style></head><body>
<header><div class="bar"><h1>💰 Surebet</h1><span id="svc" class="pill">…</span>
<nav id="nav"></nav><span style="flex:1"></span><a class="btn" href="/scrapers" style="text-decoration:none">🧩 Zberače</a> <a class="btn" href="/surebety" style="text-decoration:none">📊 Surebety</a> <a class="btn" href="/backtest" style="text-decoration:none">🧪 Backtest</a> <a class="btn" href="/kontrola" style="text-decoration:none">📈 Verzie</a> <button class="btn" onclick="logout()">Odhlásiť</button></div></header>
<main id="main"></main><div id="toast"></div>
<script>
const TABS=[["prehlad","Prehľad"],["surebety","Surebety"],["revizia","Revízie"],["historia","História"],["log","Log"],["nastavenia","Nastavenia"],["aktualizacia","Aktualizácia"]];
let tab=location.hash.slice(1)||"prehlad",timer=null,lastStatus=null,gen=0;
const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function toast(t){const e=$("#toast");e.textContent=t;e.style.display="block";clearTimeout(e._t);e._t=setTimeout(()=>e.style.display="none",4500)}
async function api(path,opt={}){opt.headers=Object.assign({"X-Panel":"1"},opt.headers||{});
 const r=await fetch(path,opt);if(r.status===401){location.href="/login";return{}}
 const j=await r.json().catch(()=>({error:"Neplatná odpoveď"}));if(!r.ok&&j.error)toast(j.error);return j}
const post=(p,body)=>api(p,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
function ago(ts){if(!ts)return"–";const s=Math.round(Date.now()/1000-ts);if(s<60)return s+" s";if(s<3600)return Math.round(s/60)+" min";if(s<86400)return Math.round(s/3600)+" h";return Math.round(s/86400)+" d"}
function fmtStart(iso){const d=new Date(iso);return d.toLocaleString("sk-SK",{weekday:"short",day:"numeric",month:"numeric",hour:"2-digit",minute:"2-digit"})}
const OUT={home:"Domáci",away:"Hostia",draw:"Remíza",over:"Over",under:"Under","1X":"1X","X2":"X2","12":"12"};
function nav(){ $("#nav").innerHTML=TABS.map(([k,l])=>`<button class="${k===tab?"on":""}" onclick="go('${k}')">${l}</button>`).join("") }
function go(k){tab=k;location.hash=k;nav();render()}
function svcPill(s){const e=$("#svc");const m={active:["ok","beží"],inactive:["bad","zastavený"],failed:["bad","chyba"],activating:["warn","štartuje"]}[s]||["warn",s];
 e.className="pill "+m[0];e.textContent="Scanner: "+m[1]}
async function status(){const j=await api("/api/status");if(!j.state&&!j.service)return;lastStatus=j;svcPill(j.service);return j}
function sbCard(sb){const hi=sb.profit>10;
 return `<div class="sbc"><div class="sbh"><div><b>${esc(sb.home)} – ${esc(sb.away)}</b>
 <div class="meta">${sb.live?'<span class="pill bad">LIVE</span> ':''}${esc(sb.sport)} · ${esc(sb.league)} · ${sb.live?esc([sb.score,sb.clock].filter(Boolean).join(" · ")||"prebieha"):fmtStart(sb.start)} · <b>${esc(sb.market)}</b>${sb.first_seen?" · nájdené pred "+ago(sb.first_seen):""}</div></div>
 ${(sb.settlement !== "verified") ? '<div class="meta">Vyhodnotenie stávky nie je overené</div>' : ""}
 <div class="profit ${hi?"hi":""}">${sb.profit.toFixed(2)} %${hi?" ⚠️":""}</div></div>
 <div class="legs">${ordLegs(sb.legs).map(l=>`<div class="leg"><div class="bk">${esc(l.bookmaker==="TipsportCZ"?"Tipsport":l.bookmaker)}</div>
 <div>${OUT[l.outcome]||esc(l.outcome)} → <span class="px">${l.price}</span></div>
 <div class="meta">${l.updated?"Kurz z obdobia "+ago(l.updated):""}</div></div>`).join("")}</div></div>`}
function provCard(p){const badge='<span class="pill bad">⚠️ VYHODNOTENIE NEOVERENÉ</span> ';
 const evs=(p.sources||[]).map(x=>`<div class="leg"><div class="bk">${esc(x.id||"")}</div>
  <div>${esc(x.home)} – ${esc(x.away)}</div><div class="meta">${esc(x.league||"?")} · ${x.start?fmtStart(x.start):"?"}</div></div>`).join("");
 const evd=p.evidence&&Object.keys(p.evidence).length?`<div class="meta">Dôkazy: ${esc(JSON.stringify(p.evidence).slice(0,300))}</div>`:"";
 return `<div class="sbc" style="border-color:#ca8a04"><div class="sbh"><div>${badge}<b>${esc(p.home)} – ${esc(p.away)}</b>
 <div class="meta">${esc(p.sport)} · ${esc(p.league)} · ${p.live?"LIVE":fmtStart(p.start)} · <b>${esc(p.market)}</b></div>
 ${(p.reasons||[]).map(r=>`<div class="meta">• ${esc(r)}</div>`).join("")}${evd}</div>
 <div class="profit" style="color:#ca8a04">~ ${p.profit.toFixed(2)} % <span class="meta">nezaručené</span></div></div>
 <div class="legs">${(p.legs||[]).map(l=>`<div class="leg"><div class="bk">${esc(l.bookmaker)}</div><div>${OUT[l.outcome]||esc(l.outcome)} → <span class="px">${l.price}</span></div></div>`).join("")}</div>
 <div class="legs">${evs||'<div class="meta">Zdrojové zápasy nie sú k dispozícii</div>'}</div>
 <div class="meta">Historický výpočet. Nie je to aktuálny tip na stávku.</div></div>`}
function diagCounts(s){const ic=s.invalid_counts||{},ac=s.ambiguous_counts||{};
 const ks=Object.entries({...ic});if(!ks.length&&!Object.keys(ac).length)return"";
 return `<div class="tw"><table><tr><th>Dôvod</th><th class="num">Počet</th></tr>
 ${ks.map(([k,n])=>`<tr><td>⛔ ${esc(k)}</td><td class="num">${n}</td></tr>`).join("")}
 ${Object.entries(ac).map(([k,n])=>`<tr><td>❓ ${esc(k)}</td><td class="num">${n}</td></tr>`).join("")}</table></div>`}

async function render(){clearInterval(timer);timer=null;const g=++gen,m=$("#main");
 if(tab==="prehlad"){const draw=async()=>{const j=await status();if(g!==gen||!j)return;const s=j.state||{};
   if(!$("#hc"))healthCheck(false);
   const src=[...(s.sources||[]),...((j.live||{}).sources||[])].map(x=>`<div class="card"><div class="k">${esc(x.name)}</div><div class="v">${x.events}</div><div class="k">zápasov</div></div>`).join("");
   const L=j.live||{};
   const hc=($("#hc")||{}).innerHTML||"";
   m.innerHTML=`<div class="row" style="margin-bottom:8px"><button class="btn primary" onclick="healthCheck(true)">🩺 Kontrola</button><button class="btn" onclick="extInfo()">🧩 Rozšírenie</button></div><div id="hc">${hc}</div><div class="grid">
   <div class="card"><div class="k">Posledný sken</div><div class="v">${s.updated?"pred "+ago(s.updated):"–"}</div><div class="k">trval ${s.scan_seconds??"–"} s</div></div>
   <div class="card"><div class="k">Spárované zápasy</div><div class="v">${s.events??"–"}</div></div>
   <div class="card"><div class="k">Surebety pri poslednom skene</div><div class="v">${s.surebets_count??"–"}</div><div class="k">min. ${s.settings?.min_profit??"?"} %</div></div>
   <div class="card"><div class="k">🔴 LIVE</div><div class="v">${L.surebets_count??"–"}</div><div class="k">${L.updated?"live zápasov "+L.events+" · pred "+ago(L.updated):"live vypnuté"}</div></div></div>
   <h2>Zdroje</h2><div class="grid">${src||'<div class="empty">Zatiaľ žiadny sken</div>'}</div>
   <h2>Čerstvosť kurzov</h2><div class="grid">${Object.entries(s.books||{}).sort((a,b)=>(a[1].age_med??1e9)-(b[1].age_med??1e9)).map(([b,v])=>{const f=x=>x==null?"–":x<90?x+" s":x<5400?Math.round(x/60)+" min":(x/3600).toFixed(1)+" h";const c=v.age_med==null?"":v.age_med<60?"#16a34a":v.age_med<300?"#ca8a04":"#dc2626";return `<div class="card"><div class="k">${esc(b==="TipsportCZ"?"Tipsport":b)}</div><div class="v" style="color:${c}">${f(v.age_med)}</div><div class="k">typický vek · 10 % starších ako ${f(v.age_p90)} · ${v.quotes} kurzov</div></div>`}).join("")||'<div class="empty">–</div>'}</div>
   ${s.hybrid?.enabled?`<div class="card"><b>Hybrid Fortuna + Tipsport</b><div class="meta">Použité trhy: PulseScore ${esc(s.hybrid.pulsescore||0)} · Chrome ${esc(s.hybrid.chrome||0)} · cielené obnovy Tipsportu za minútu ${esc(s.hybrid.tipsport_last_min||0)} · doplňanie starých z Chrome: Fortuna ${esc(s.hybrid.fill_fortuna||0)}, DOXXbet ${esc(s.hybrid.fill_doxx||0)} zápasov</div>${s.hybrid.stale_fallback?`<div class="meta">⚠️ ${esc(s.hybrid.stale_fallback)} trhov zatiaľ používa staršie dáta; čerstvá náhrada z Chrome nie je dostupná.</div>`:''}${Object.entries(s.hybrid.by_book||{}).map(([b,v])=>`<div class="meta">${esc(b)}: PS ${esc(v.pulsescore)} · Chrome ${esc(v.chrome)} · staré ${esc(v.stale)} (bez Chrome ${esc(v.stale_no_chrome)}, vek PS med ${esc(v.stale_age_med??'–')} s / p90 ${esc(v.stale_age_p90??'–')} s)</div>`).join('')}</div>`:''}
   ${s.bet365_chrome?.enabled?`<div class="card"><b>Bet365 Chrome pilot</b><div class="meta">Chrome ${esc(s.bet365_chrome.chrome||0)} trhov · prednosť PulseScore ${esc(s.bet365_chrome.pulsescore||0)} · nezhodné zápasy ${esc(s.bet365_chrome.rejected||0)}. Čerstvé zachytené zápasy ${esc(s.bet365_chrome.captured_events||0)}. Automat zapni v rozšírení: Spustiť Bet365.</div></div>`:""}
   <h2>Ovládanie</h2><div class="row">
   <button class="btn primary" onclick="svc('restart')">Reštartovať scanner</button>
   <button class="btn" onclick="svc('start')">Spustiť</button><button class="btn danger" onclick="svc('stop')">Zastaviť</button>
   <button class="btn" onclick="tg()">Test Telegramu</button>
   <button class="btn" onclick="tgChats()">Zistiť ID kanála</button></div>
   ${((j.live||{}).surebets||[]).length?`<h2>🔴 LIVE · posledný sken</h2><div class="sb">${j.live.surebets.slice(0,5).map(sbCard).join("")}</div>`:""}
   <h2>Prematch · posledný sken</h2><p class="meta">Panel neoveruje aktuálne kurzy. Ide o záznam výpočtu, nie tip na stávku.</p>
   <div class="sb">${(s.surebets||[]).slice(0,5).map(sbCard).join("")||'<div class="empty">Žiadne zaznamenané surebety nad minimom</div>'}</div>`};
  await draw();if(g===gen)timer=setInterval(draw,10000)}
 if(tab==="surebety"){const draw=async()=>{const j=await status();if(g!==gen||!j)return;const s=j.state||{};
   const L=j.live||{};
   m.innerHTML=`<p class="meta">Výsledky posledných skenov. Aktuálnosť zhody a kurzov overuje Inšpektor; panel nezobrazuje použiteľné tikety ani vklady.</p>
   ${L.updated?`<h2>🔴 LIVE (${L.surebets_count??0})</h2><div class="sb">${(L.surebets||[]).map(sbCard).join("")}</div>`:""}
   <h2>Prematch (${s.surebets_count??0})</h2>
   <span class="meta">sken pred ${ago(s.updated)}</span><div class="sb" style="margin-top:12px">
   ${(s.surebets||[]).map(sbCard).join("")||'<div class="empty">Žiadne zaznamenané surebety nad minimom</div>'}</div>
   ${((s.provisional||[]).length)?`<h2>⚠️ Neisté pri poslednom skene (${s.provisional.length})</h2><div class="sb">${s.provisional.map(provCard).join("")}</div>`:""}
   ${((L.provisional||[]).length)?`<h2>⚠️ LIVE neisté pri poslednom skene (${L.provisional.length})</h2><div class="sb">${L.provisional.map(provCard).join("")}</div>`:""}
   ${diagCounts(s)?`<h2>Diagnostika párovania</h2>${diagCounts(s)}`:""}`};
  await draw();if(g===gen)timer=setInterval(draw,5000)}
 if(tab==="revizia"){const draw=async()=>{const j=await api("/api/review");if(!j.open&&!j.history)return;
   const h=j.health||{};
   const card=r=>{const ev=(r.sources||[]).map(s=>`<div class="leg"><div class="bk">${esc(s.book)}</div>
     <div>${esc(s.home)} – ${esc(s.away)}</div><div class="meta">${esc(s.league||"?")} · ${s.start?fmtStart(s.start):"?"}${s.live?" · LIVE":""}</div></div>`).join("");
    const evid=r.evidence&&Object.keys(r.evidence).length?`<div class="meta">Dôkazy: ${esc(JSON.stringify(r.evidence).slice(0,300))}</div>`:"";
    return `<div class="sbc" style="border-color:#ca8a04"><div class="sbh"><div>
     <b>${esc((r.sources||[]).map(s=>(s.home||"?")+" – "+(s.away||"?")).join(" ⚔️ "))}</b>
     <div class="meta">#${r.id} · otvorené pred ${ago(r.opened_at)}</div>
     ${(r.reasons||[]).map(x=>`<div class="meta">• ${esc(x)}</div>`).join("")}${evid}</div></div>
     <div class="legs">${ev}</div>
     <div class="row" style="margin-top:10px">
      <button class="btn primary" onclick="rvResolve(${r.id},'confirm')">✅ Potvrdiť</button>
      <button class="btn" onclick="rvResolve(${r.id},'confirm_swapped')">🔁Potvr</button>
      <button class="btn danger" onclick="rvResolve(${r.id},'reject')">❌ Iný zápas</button></div></div>`};
   const hist=r=>`<tr><td>${esc(r.status)}</td><td>${esc((r.verdict||"?"))}</td><td>${esc(r.resolver||r.author||"?")}</td>
     <td>${esc(r.pair_key.slice(0,60))}</td><td>${ago(r.resolved_at||r.opened_at)}</td>
     <td>${r.verdict&&!r.revoked?`<button class="btn" onclick="rvRevoke('${encodeURIComponent(r.pair_key)}')">Zrušiť</button>`:""}</td></tr>`;
   m.innerHTML=`<div class="row" style="justify-content:space-between"><h2 style="margin:0">Revízie párovania (${(j.open||[]).length} otvorených)</h2>
    <span class="meta">${h.ok===false?'<span class="pill bad">register nedostupný</span>':(h.stateless?'<span class="pill warn">stateless</span>':'<span class="pill ok">register OK</span>')}</span></div>
   <div class="sb" style="margin-top:12px">${(j.open||[]).map(card).join("")||'<div class="empty">Žiadne otvorené revízie</div>'}</div>
   <h2>Diagnostika párovania</h2><div id="diag"></div>
   <h2>História (posledných ${(j.history||[]).length})</h2>
   <div class="tw"><table><tr><th>Status</th><th>Verdikt</th><th>Vyriešil</th><th>Pár</th><th>Kedy</th><th></th></tr>
   ${(j.history||[]).map(hist).join("")}</table></div>`;
   api("/api/diagnostics").then(d=>{const diag=$("#diag");if(!diag||!d)return;
    const tbl=(t,o)=>Object.keys(o||{}).length?`<h3 style="margin:14px 0 6px">${t}</h3><div class="tw"><table>
     ${Object.entries(o).map(([k,n])=>`<tr><td>${esc(k)}</td><td class="num">${n}</td></tr>`).join("")}</table></div>`:"";
    diag.innerHTML=tbl("⛔ DISTINCT podľa veto",d.distinct)+tbl("❓ AMBIGUOUS podľa dôvodu",d.ambiguous)
     +tbl(" Invalid podľa dôvodu",d.invalid)+tbl("⚠️ Neisté príležitosti (šport × stávkovky)",d.provisional)})}
   if(!window.rvResolve){window.rvResolve=async(rid,v)=>{const j=await post("/api/review/"+rid+"/resolve",{verdict:v});
    toast(j.error||((j.already?"Už bolo vyriešené: ":"Zapísané: ")+v));draw()}
    window.rvRevoke=async pk=>{const j=await post("/api/review/override/revoke",{pair_key:decodeURIComponent(pk)});
    toast(j.error||(j.revoked?"Verdikt zrušený – pár sa znova otvorí":"Nič na zrušenie"));draw()}}
   await draw()}
 if(tab==="historia"){const j=await api("/api/history?limit=5000");if(g!==gen)return;const all=j.rows||[],rows=all.slice(0,500);
  m.innerHTML=`<div class="row" style="justify-content:space-between"><h2 style="margin:0">Odoslané notifikácie (${all.length})</h2>
  <div class="row"><button class="btn primary" onclick="tipsReport()">⏱️ Ako dlho tipy platili</button>
  <a class="btn" href="/api/tips">⬇️ Dáta tipov</a><button class="btn" onclick="liveReport()">📊 Live analýza</button>
  <a class="btn" href="/api/research">⬇️ Stiahnuť live dáta (výskum)</a></div></div><pre id="lrep" style="white-space:pre-wrap;font-size:13px"></pre>${histStats(all)}${rows.length?`<div class="tw"><table><tr><th>Odoslané</th><th>Zápas</th><th>Trh</th><th>Stávkovky</th><th class="num">Zisk</th><th>Vydržal</th></tr>
  ${rows.map(r=>`<tr><td>${new Date(r.sent_at*1000).toLocaleString("sk-SK",{day:"numeric",month:"numeric",hour:"2-digit",minute:"2-digit"})}</td>
  <td>${r.test?'<span class="pill">🧪 TEST</span> ':''}${r.live?'<span class="pill bad">LIVE</span> ':''}${esc(r.home)} – ${esc(r.away)}<div class="meta">${esc(r.league)} · ${r.live?esc([r.score,r.clock].filter(Boolean).join(" · ")):fmtStart(r.start)}</div></td><td>${esc(r.market)}</td>
  <td>${ordLegs(r.legs).map(l=>esc(l.bookmaker)+" "+l.price).join("<br>")}${r.silent?'<div class="meta">🔇 len server</div>':""}</td><td class="num"><b>${r.profit.toFixed(2)} %</b></td><td>${lifeCell(r)}</td></tr>`).join("")}</table></div>`:'<div class="empty">Zatiaľ nič</div>'}`}
 if(tab==="log"){const draw=async()=>{const j=await api("/api/log?n=300");if(g!==gen)return;const el=$("#logpre");const atEnd=!el||el.scrollTop+el.clientHeight>=el.scrollHeight-30;
   m.innerHTML=`<div class="row" style="justify-content:space-between"><h2 style="margin:0">Log scannera</h2><span class="meta">obnovuje sa každých 5 s</span></div>
   <pre id="logpre" style="margin-top:12px">${esc((j.lines||[]).join("\\n"))}</pre>`;const p=$("#logpre");if(atEnd)p.scrollTop=p.scrollHeight};
  await draw();if(g===gen)timer=setInterval(draw,5000)}
 if(tab==="nastavenia"){const j=await api("/api/settings");if(g!==gen||!j.settings)return;
  const PROV_SK={pulsescore:"Tipsport (z PulseScore)",bet365:"Bet365 – zoznamy zápasov",bet365detail:"Bet365 – detail líg (góly, handicap)",extension:"Rozšírenie/zberač (Fortuna, Niké, DOXXbet, Tipsport z Chrome…)",polymarket:"Polymarket",fortuna:"Fortuna – priamy zdroj",oddspapi:"OddsPapi"};
  const f=s=>{if(s.type==="providers"){const on=s.value.split(",").map(x=>x.trim());
     return `<label><span class="lbl">${esc(s.label)}</span><div class="chk">${j.providers.map(p=>`<label><input type="checkbox" data-prov value="${p}" ${on.includes(p)?"checked":""}>${esc(PROV_SK[p]||p)}</label>`).join("")}</div></label>`}
   if(s.type==="list")return `<label><span class="lbl">${esc(s.label)}</span><textarea data-k="${s.key}">${esc(s.value.split(",").map(x=>x.trim()).filter(Boolean).join("\\n"))}</textarea></label>`;
   return `<label><span class="lbl">${esc(s.label)}</span><input data-k="${s.key}" value="${esc(s.value)}" ${s.type==="number"?'inputmode="decimal"':""}></label>`};
  const BC=j.book_choices||{};
  const simple=j.settings.filter(s=>!["list","providers"].includes(s.type)&&!BC[s.key]);
  const bookCard=Object.entries(BC).map(([k,c])=>{const cur=(j.settings.find(s=>s.key===k)||{value:""}).value.split(",").map(x=>x.trim()).filter(Boolean);
    const known=c.items.map(i=>i[0]);const extra=cur.filter(x=>!known.includes(x));
    return `<div class="card form"><b>${esc(c.title)}</b><div class="chk" data-books="${k}">${c.items.map(i=>`<label><input type="checkbox" value="${esc(i[0])}" ${cur.includes(i[0])?"checked":""}>${esc(i[1])}</label>`).join("")}</div>
    ${extra.length?`<input type="hidden" data-books-extra="${k}" value="${esc(extra.join(","))}">`:""}</div>`}).join("");
  m.innerHTML=`<h2>Ktoré stávkovky zbierať</h2><div class="card form"><b>Hlavné zdroje (Tipsport, Bet365, zberače)</b>${j.settings.filter(s=>s.type==="providers").map(f).join("")}</div>${bookCard}<p class="meta">Zaškrtni, ktoré chceš. Na konci stránky klikni „Uložiť a reštartovať scanner“.</p><h2>Rýchle nastavenie</h2><div class="row"><button class="btn" onclick="preset('server')">Preset: server (bez Fortuny)</button>
  <button class="btn" onclick="preset('mac')">Preset: s Fortunou</button></div>
  <h2>Nastavenia</h2><div class="form card"><div class="two">${simple.map(f).join("")}</div>
  <div class="two">${j.settings.filter(s=>s.type==="list").map(f).join("")}</div></div>
  <h2>Kľúče</h2><div class="form card"><p class="meta" style="margin:0">Zobrazujú sa len posledné 4 znaky. Vyplň len to, čo chceš zmeniť.</p>
  <div class="two">${j.secrets.map(s=>`<label><span class="lbl">${esc(s.label)} ${s.masked?`<span class="meta">(${esc(s.masked)})</span>`:'<span class="pill bad">nenastavené</span>'}</span>
  <input type="password" data-secret="${s.key}" autocomplete="off" placeholder="nová hodnota"></label>`).join("")}</div></div>
  <div class="row" style="margin-top:16px"><button class="btn primary" id="savebtn" onclick="save()">Uložiť a reštartovať scanner</button></div>`}
 if(tab==="aktualizacia"){const v=await api("/api/version");if(g!==gen)return;
  m.innerHTML=`<h2>Aktualizácia scannera</h2>
  <p class="meta">Aktuálna verzia: ${v.source?esc(v.source)+(v.commit?" · commit "+esc(v.commit.slice(0,7)):"")+" · pred "+ago(v.updated):"pôvodná inštalácia"}</p>
  <div class="card form"><b>Z GitHubu</b><p style="margin:0" class="meta">Stiahne najnovšiu verziu z repozitára (nastav repozitár a token v Nastaveniach).</p>
  <div class="row"><button class="btn primary" id="ghbtn" onclick="ghUpdate()">Aktualizovať z GitHubu</button></div></div>
  <div class="card form" style="margin-top:12px"><b>Zo súboru</b><p style="margin:0" class="meta">Nahraj zip (od Clauda alebo „Download ZIP“ z GitHubu). Nastavenia a kľúče (.env) ostanú nedotknuté.</p>
  <input type="file" id="zip" accept=".zip"><div class="row"><button class="btn" id="upbtn" onclick="upload()">Nahrať a reštartovať</button></div></div>
  <pre id="upout" style="display:none;margin-top:12px"></pre>`}}
async function svc(a){if(a==="stop"&&!confirm("Naozaj zastaviť scanner?"))return;const j=await post("/api/service/"+a);svcPill(j.service);toast(j.ok?"Hotovo":"Chyba: "+(j.output||""))}
async function tg(){const j=await post("/api/telegram-test");toast(j.output||"")}
async function tgChats(){const j=await post("/api/telegram-chats");alert2(j.output||"")}
function alert2(t){const d=document.createElement("div");d.className="card";d.style.cssText="position:fixed;left:50%;top:20%;transform:translateX(-50%);z-index:99;max-width:90vw;white-space:pre-wrap;user-select:all";d.textContent=t.split(" · ").join("\\n")+"\\n\\n(ťukni sem pre zavretie)";d.onclick=()=>d.remove();document.body.appendChild(d)}
async function preset(n){if(!confirm("Prepíše zdroje, ligy a intervaly nastavením '"+n+"'. Pokračovať?"))return;const j=await post("/api/preset/"+n);toast(j.output||"");render()}
async function save(){const b=$("#savebtn");b.disabled=true;const settings={},secrets={};
 document.querySelectorAll("[data-k]").forEach(e=>settings[e.dataset.k]=e.value);
 document.querySelectorAll("[data-books]").forEach(d=>{const k=d.dataset.books;const on=[...d.querySelectorAll("input:checked")].map(e=>e.value);
  const ex=document.querySelector(`[data-books-extra="${k}"]`);settings[k]=on.concat(ex&&ex.value?ex.value.split(","):[]).join(",")});
 const prov=[...document.querySelectorAll("[data-prov]")].filter(e=>e.checked).map(e=>e.value);if(prov.length)settings.PROVIDERS=prov.join(",");
 document.querySelectorAll("[data-secret]").forEach(e=>{if(e.value.trim())secrets[e.dataset.secret]=e.value.trim()});
 const j=await post("/api/settings",{settings,secrets,restart:true});b.disabled=false;if(j.ok){toast("Uložené, scanner sa reštartuje.");svcPill(j.service);render()}}
const BOOK_ORDER=["TipsportCZ","Bet365","FortunaSK","Pinnacle","Orbit","Stake"];
function ordLegs(legs){const rk=l=>{const i=BOOK_ORDER.findIndex(b=>l.bookmaker.startsWith(b));return i<0?99:i};return [...legs].sort((a,b)=>rk(a)-rk(b)||a.bookmaker.localeCompare(b.bookmaker))}
const SPORT_SK={soccer:"Futbal",tennis:"Tenis",tabletennis:"Stolný tenis",icehockey:"Hokej",esports:"Esporty",volleyball:"Volejbal",basketball:"Basketbal",handball:"Hádzaná"};
function histStats(rows){if(!rows.length)return"";const by={},pairs={};
 for(const r of rows){const k=r.sport||"?";const b=by[k]||(by[k]={n:0,live:0,p:0});b.n++;if(r.live)b.live++;b.p+=r.profit||0;
  const pr=[...new Set(r.legs.map(l=>l.bookmaker==="TipsportCZ"?"Tipsport":l.bookmaker))].sort().join(" + ");pairs[pr]=(pairs[pr]||0)+1}
 const first=Math.min(...rows.map(r=>r.sent_at||Infinity));
 const sp=Object.entries(by).sort((a,b)=>b[1].n-a[1].n).map(([k,b])=>`<tr><td>${esc(SPORT_SK[k]||k)}</td><td class="num"><b>${b.n}</b></td><td class="num">${b.n-b.live}</td><td class="num">${b.live}</td><td class="num">${(b.p/b.n).toFixed(2)} %</td></tr>`).join("");
 const pp=Object.entries(pairs).sort((a,b)=>b[1]-a[1]).slice(0,10).map(([k,n])=>`<tr><td>${esc(k)}</td><td class="num"><b>${n}</b></td></tr>`).join("");
 const nSil=rows.filter(r=>r.silent).length;
 return `<h3>Štatistika – ${rows.length} tipov${nSil?` (z toho 🔇 len server: ${nSil})`:""} od ${new Date(first*1000).toLocaleString("sk-SK",{day:"numeric",month:"numeric",hour:"2-digit",minute:"2-digit"})}</h3>
 <div class="two"><div class="tw"><table><tr><th>Šport</th><th class="num">Tipov</th><th class="num">Prematch</th><th class="num">Live</th><th class="num">Ø zisk</th></tr>${sp}</table></div>
 <div class="tw"><table><tr><th>Stávkovky</th><th class="num">Tipov</th></tr>${pp}</table></div></div>
 ${aheadStats(rows)}`}
function aheadStats(rows){const pre=rows.filter(r=>!r.live&&r.start&&r.sent_at);if(!pre.length)return"";
 const B=[[0,3],[3,6],[6,12],[12,24],[24,36],[36,48],[48,1e9]],g=B.map(()=>[]);
 for(const r of pre){const h=(Date.parse(r.start)/1000-r.sent_at)/3600;const i=B.findIndex(([a,b])=>h>=a&&h<b);if(i>=0)g[i].push(r)}
 const med=a=>{if(!a.length)return null;const s=[...a].sort((x,y)=>x-y);return s[Math.floor(s.length/2)]};
 const tr=B.map(([a,b],i)=>{const rs=g[i];if(!rs.length)return"";const lf=rs.filter(r=>r.life!=null);
  const m=med(lf.map(r=>r.life)),ok=lf.length?Math.round(lf.filter(r=>r.life>=60||r.life_alive).length/lf.length*100):null;
  return `<tr><td>${b>1e8?a+"+ h":a+"–"+b+" h"}</td><td class="num"><b>${rs.length}</b></td><td class="num">${(rs.reduce((x,r)=>x+r.profit,0)/rs.length).toFixed(2)} %</td>
  <td class="num">${m==null?"–":dur(m)}</td><td class="num">${ok==null?"–":ok+" %"}</td><td class="num">${lf.length}</td></tr>`}).join("");
 return `<h3>Prematch podľa času do začiatku zápasu</h3><div class="tw"><table><tr><th>Do zápasu</th><th class="num">Tipov</th><th class="num">Ø zisk</th>
 <th class="num">Medián „Vydržal“</th><th class="num">Platil ≥ 1 min</th><th class="num">Zmeraných</th></tr>${tr}</table></div>
 <div class="meta">„Vydržal“ sa meria od 5. 11. večer – staršie tipy ho nemajú.</div>`}
async function extInfo(){const el=$("#hc");const j=await api("/api/ingest-info");if(!j||!el)return;
 const b=Object.entries(j.status||{}).map(([k,v])=>`<div class="meta">${v.blocked?"⛔ BLOKUJE (HTTP "+esc(v.blocked.status)+") – zber zastavený na 30 min · ":""}${esc(k)}: ${v.files} uložených odpovedí${v.last?" · posledná pred "+ago(v.last):" · zatiaľ nič neprišlo"} · živé správy ${(v.ws_bytes/1e6).toFixed(1)} MB${v.ws_last?" · pred "+ago(v.ws_last):""}</div>`).join("");
 el.innerHTML=`<div class="card"><div class="k">Chrome rozšírenie – nastavenie</div><div class="meta">Adresa servera: <b>${esc(j.server)}</b></div><div class="meta">Token: <code style="user-select:all">${esc(j.token)}</code></div>${b}</div>`}
async function healthCheck(manual){const el=$("#hc");if(el&&manual)el.innerHTML='<div class="meta">Kontrolujem…</div>';
 const j=await api("/api/health");const box=$("#hc");if(!box||!j||!j.checks)return;const ic={ok:"✅",warn:"⚠️",bad:"❌"};
 const head=j.summary.bad?`❌ ${j.summary.bad} problém(y)`:j.summary.warn?`⚠️ ${j.summary.warn} upozornenie(a)`:"✅ Všetko ide správne";
 box.innerHTML=`<div class="card" style="margin-bottom:10px"><b>${head}</b>${j.checks.filter(c=>manual||c.level!=="ok").map(c=>`<div style="margin-top:6px">${ic[c.level]} ${esc(c.title)}${c.detail?`<div class="meta">${esc(c.detail)}</div>`:""}</div>`).join("")}</div>`}
function dur(s){s=Math.round(s);return s<60?s+" s":s<3600?Math.floor(s/60)+" min "+String(s%60).padStart(2,"0")+" s":Math.floor(s/3600)+" h "+String(Math.floor(s%3600/60)).padStart(2,"0")+" min"}
function lifeCell(r){if(r.life!=null)return `<b>${r.life_alive?"✅ ":"⏱️ "}${r.life_alive?"> ":""}${dur(r.life)}</b><div class="meta">${esc(r.life_reason)}</div>`;
 const age=Date.now()/1000-(r.sent_at||0);return age<(r.live?900:6*3600)?'<span class="meta">sleduje sa…</span>':'<span class="meta">–</span>'}
async function tipsReport(){const el=$("#lrep");el.textContent="Počítam…";const j=await api("/api/tips-report");el.textContent=(j&&j.text)||"Chyba"}
async function liveReport(){const el=$("#lrep");el.textContent="Počítam…";const j=await api("/api/research-report");el.textContent=(j&&j.text)||"Chyba"}
async function upload(){const f=$("#zip").files[0];if(!f)return toast("Vyber zip súbor");const b=$("#upbtn");b.disabled=true;
 const fd=new FormData();fd.append("file",f);const j=await api("/api/update",{method:"POST",body:fd});b.disabled=false;
 const o=$("#upout");o.style.display="block";o.textContent=j.output||j.error||"";if(j.ok)setTimeout(()=>location.reload(),6000)}
async function ghUpdate(){if(!confirm("Stiahnuť najnovšiu verziu z GitHubu a reštartovať?"))return;const b=$("#ghbtn");b.disabled=true;
 const j=await post("/api/update-github");b.disabled=false;const o=$("#upout");o.style.display="block";o.textContent=j.output||j.error||"";
 if(j.ok)setTimeout(()=>location.reload(),6000)}
async function logout(){await post("/api/logout");location.href="/login"}
nav();render();status();setInterval(()=>{if(!["prehlad","surebety"].includes(tab))status()},15000);
</script></body></html>"""


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env = envfile.read()
    host = env.get("WEB_HOST", "0.0.0.0")
    port = int(env.get("WEB_PORT", "8090"))
    app = create_app()

    def _regression_loop():
        from . import regression
        while True:
            try:
                _, out = _run(["journalctl", "-u", SERVICE, "-n", "800", "--no-pager", "-o", "short-iso"])
                errs = sum(1 for l in out.splitlines() if " ERROR " in l or "Traceback" in l)
                regression.record(errs)
            except Exception:  # noqa: BLE001 – sledovanie nesmie zhodiť panel
                log.exception("Kontrola verzií zlyhala")
            time.sleep(60)
    import threading
    threading.Thread(target=_regression_loop, daemon=True).start()
    try:
        from waitress import serve
        log.info("Panel beží na http://%s:%d", host, port)
        serve(app, host=host, port=port, threads=4)
    except ImportError:
        app.run(host=host, port=port)


if __name__ == "__main__":
    main()


"""Hotové nastavenia – zapíšu sa do .env (kľúče a Telegram ostanú nedotknuté).

    ./venv/bin/python -m surebet.preset server   # server: Tipsport CZ + Bet365 cez PulseScore, bez Fortuny
    ./venv/bin/python -m surebet.preset mac      # Mac: to isté + Fortuna (funguje zo slovenskej IP)
"""
import sys

BET365_DETAIL = ("United Kingdom||England Premier League,United Kingdom||England Championship,"
                 "United Kingdom||England FA Cup,Spain||Spain La Liga,Spain||Spain Segunda,Italy||Italy Serie A,"
                 "Italy||Italy Serie B,Germany||Germany Bundesliga I,Germany||Germany Bundesliga II,"
                 "Germany||Germany 3. Liga,France||France Ligue 1,France||France Ligue 2,"
                 "Europe||Netherlands Eredivisie,Europe||Portugal Primeira Liga,Europe||Portugal Segunda Liga,"
                 "Europe||Türkiye Super Lig,Europe||Türkiye 1 Lig,Europe||Belgium First Division A,"
                 "Europe||Czechia First League,Europe||Slovakia Super Liga,Europe||Poland Ekstraklasa,"
                 "UEFA Competitions||UEFA Champions League,UEFA Competitions||UEFA Europa League,"
                 "UEFA Competitions||UEFA Conference League,United Kingdom||Scotland Premiership,"
                 "Europe||Austria Bundesliga,Europe||Denmark Superligaen,Europe||Greece Super League 1,"
                 "Europe||Switzerland Super League,United Kingdom||Scotland Championship,"
                 "United Kingdom||England EFL Cup,United Kingdom||Northern Ireland Premier,"
                 "Europe||Czechia 2. Liga,Europe||Poland I Liga,Europe||Austria 2. Liga,Europe||Denmark Division 1,"
                 "Europe||Belgium First Division B,Europe||Switzerland Challenge League,Europe||Norway Eliteserien,"
                 "Europe||Croatia HNL,Europe||Hungary NB I,Europe||Slovenia Prva Liga,Europe||Finland Veikkausliiga,"
                 "The Americas||Brazil Serie A,The Americas||Brazil Serie B,The Americas||USA MLS,"
                 "The Americas||USA USL Championship,The Americas||Mexico Liga MX,The Americas||Chile Liga de Primera,"
                 "The Americas||Colombia Primera A,The Americas||Paraguay Division Profesional,The Americas||Peru Liga 1,"
                 "The Americas||Costa Rica Primera Division,Rest of the World||Japan J-League,"
                 "Rest of the World||Japan J2-League,Rest of the World||China Super League,Australia||Australia A-League,"
                 "Internationals||UEFA Nations League A,Internationals||UEFA Nations League B,"
                 "UEFA Competitions||UEFA Youth League,UEFA Competitions||UEFA Youth League Domestic Path,"
                 "Europe||Netherlands Eerste Divisie,Europe||Bulgaria First League,Europe||Hungary NB II,"
                 "Rest of the World||AFC Champions League Elite,Rest of the World||AFC Champions League Two,"
                 "Europe||Slovakia Cup")
TIPSPORT_DETAIL = ("1. anglická liga,2. anglická liga,Anglický FA Cup,1. španělská liga,2. španělská liga,"
                   "1. italská liga,2. italská liga,1. německá liga,2. německá liga,3. německá liga,"
                   "1. francouzská liga,2. francouzská liga,1. nizozemská liga,1. portugalská liga,"
                   "2. portugalská liga,1. turecká liga,2. turecká liga,1. belgická liga,Česká Chance Liga,"
                   "1. slovenská liga,1. polská liga,Liga mistrů,Evropská liga,Konferenční liga,1. skotská liga,"
                   "1. rakouská liga,1. dánská liga,1. řecká liga,1. švýcarská liga,2. skotská liga,"
                   "Anglický ligový pohár,1. severoirská liga,Česká Chance Národní Liga,2. polská liga,"
                   "2. rakouská liga,2. dánská liga,2. belgická liga,2. švýcarská liga,1. norská liga,"
                   "1. chorvatská liga,1. maďarská liga,1. slovinská liga,1. finská liga,1. brazilská liga,"
                   "2. brazilská liga,MLS,USA - USL Championship,1. mexická liga,1. chilská liga,"
                   "1. kolumbijská liga,1. paraguayská liga,1. peruánská liga,1. kostarická liga,"
                   "1. japonská liga,2. japonská liga,1. čínská liga,1. australská liga,"
                   "UEFA - Liga národů,UEFA Youth League,2. nizozemská liga,1. bulharská liga,2. maďarská liga,"
                   "AFC - Liga mistrů Elite,AFC - Liga mistrů Two,Slovenský pohár,2. slovenská liga,"
                   "1. rumunská liga,2. rumunská liga,1. jihokorejská liga,2. jihokorejská liga,"
                   # hokej: víťaz a góly "do rozhodnutí" (s predĺžením) = rovnaké ako Money Line/Total na Bet365
                   "ice-hockey:Česká Tipsport extraliga,ice-hockey:Slovenská Tipsport liga,ice-hockey:NHL,"
                   "ice-hockey:Švédská liga,ice-hockey:Finská liga,ice-hockey:Švýcarská liga,"
                   "ice-hockey:Německá liga,ice-hockey:AHL,ice-hockey:Liga mistrů,ice-hockey:Česká Maxa liga")

COMMON = {
    "PULSESCORE_SPORTS": "soccer,tennis,volleyball,esports,ice-hockey",   # bez stolného tenisu (Bet365 v PulseScore ho nemá)
    "PULSESCORE_MAX_PAGES": "10",
    "PULSESCORE_BOOKS_INTERVAL_SEC": "2",   # Pinnacle/Orbit/Stake: hneď ďalšie kolo
    "PULSESCORE_INTERVAL_SEC": "2",    # Tipsport /events: po kole hneď ďalšie (limit 1 req/s stráži RateLimiter)
    "PULSESCORE_DETAIL_LEAGUES": TIPSPORT_DETAIL,
    "BET365_SPORTS": "soccer,tennis,volleyball,esports,ice-hockey",
    "BET365_INTERVAL_SEC": "60",
    "BET365_DETAIL_LEAGUES": BET365_DETAIL,
    "BET365_DETAIL_INTERVAL_SEC": "30",    # pauza po kole; vzdialené ligy idú len raz za 10 min (BET365_DETAIL_WARM_SEC)
    "INTERVAL_SEC": "60",
    "LIVE_ENABLED": "1",
    "LIVE_INTERVAL_SEC": "3",
    "PULSESCORE_BOOKS": "ps3838,orbitxch,stake",   # Pinnacle (Pinbet88) a burza Orbit cez Bet-Football + Stake
    "LIVE_BOOKS": "ps3838,orbitxch",
    "LIVE_SPORTS": "soccer,esports",   # tenis/stolný tenis: kurz sa mení po každom bode; esporty vyhodnotí live výskum
    "LIVE_MIN_PROFIT": "1.0",
    "LIVE_MAX_PROFIT": "8",
    "LIVE_MAX_AGE_SEC": "30",
    "LIVE_TIPSPORT_MAX_AGE_SEC": "15",
    "LIVE_GOAL_COOLDOWN_SEC": "30",
    "LIVE_CONFIRM_SEC": "10",          # live výskum 4.–5. 11.: futbal 8/8 vsaditeľných (predtým 3/5)
}
PRESETS = {
    "server": {**COMMON, "PROVIDERS": "pulsescore,bet365,bet365detail"},   # Fortuna: 403 mimo SK IP (7. 11.)
    "mac": {**COMMON, "PROVIDERS": "fortuna,pulsescore,bet365,bet365detail"},
}


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name not in PRESETS:
        raise SystemExit(__doc__)
    from . import envfile
    envfile.write(PRESETS[name])        # .env s právami 600 (kľúče číta len vlastník)
    print(f"Nastavenie '{name}' zapísané do .env. Zdroje: {PRESETS[name]['PROVIDERS']}")


if __name__ == "__main__":
    main()

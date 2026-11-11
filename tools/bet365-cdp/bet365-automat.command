#!/bin/bash
# Bet365 automat v samostatnom okne Chrome – dvojklik spustí, Ctrl+C (alebo zatvorenie tohto okna) zastaví.
cd "$(dirname "$0")" || exit 1
PORT=9222
PROFILE="$HOME/surebet/bet365-profil"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

if ! command -v node >/dev/null 2>&1 || ! node -e 'process.exit(typeof WebSocket==="function"&&typeof fetch==="function"?0:1)' 2>/dev/null; then
  echo "Chýba Node.js vo verzii 22 alebo novšej."
  echo "Otvorím stránku nodejs.org – stiahni a nainštaluj verziu LTS, potom spusti tento súbor znova."
  open "https://nodejs.org/" 2>/dev/null
  read -r -p "Stlač Enter na zatvorenie."; exit 1
fi

if [ ! -s config.json ]; then
  echo "Prvé spustenie – nastavenie (uloží sa len v tomto Macu, súbor config.json)."
  read -r -p "Adresa servera [http://161.97.76.215:8090]: " S; S="${S:-http://161.97.76.215:8090}"
  echo "Token nájdeš v paneli: Zdravie -> Chrome rozšírenie – nastavenie -> Token (rovnaký ako v rozšírení)."
  read -r -s -p "Vlož token (nezobrazí sa) a stlač Enter: " T; echo
  [ -z "$T" ] && { echo "Token je prázdny."; read -r -p "Stlač Enter."; exit 1; }
  SB_S="$S" SB_T="$T" node -e 'require("fs").writeFileSync("config.json",JSON.stringify({server:process.env.SB_S.trim(),token:process.env.SB_T.trim()}),{mode:0o600})' || exit 1
  chmod 600 config.json
fi

if ! curl -s -m 2 "http://127.0.0.1:$PORT/json/version" >/dev/null; then
  [ -x "$CHROME" ] || { echo "Nenašiel som Google Chrome v /Applications."; read -r -p "Stlač Enter."; exit 1; }
  # Úvodná stránka: Bet365 len keď ho program má zbierať (kvôli prihláseniu); inak prázdna.
  START=$(node -e 'let c={};try{c=JSON.parse(require("fs").readFileSync("config.json","utf8"))}catch(e){};const s=Array.isArray(c.sites)?c.sites:["bet365"];console.log(s.includes("bet365")?"https://www.365365104.com/":"about:blank")')
  echo "Spúšťam samostatné okno Chrome (vlastný profil: $PROFILE)…"
  mkdir -p "$PROFILE"
  # Ladiaci port počúva len na tomto Macu (127.0.0.1). Bežný Chrome s tvojím profilom ostáva nedotknutý.
  "$CHROME" --remote-debugging-port=$PORT --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check \
    --window-size=1100,900 "$START" >/dev/null 2>&1 &
  for i in 1 2 3 4 5 6 7 8 9 10; do sleep 1; curl -s -m 2 "http://127.0.0.1:$PORT/json/version" >/dev/null && break; done
fi

echo
echo "Automat beží. Ak zbiera aj Bet365: v okne Chrome, ktoré sa otvorilo, sa (ak treba) prihlás na Bet365 – heslo zadávaš len ty."
echo "Program si otvorí vlastné okná (nechaj ich otvorené, môžu byť prekryté); ostatných kariet sa nedotýka. Zastavenie: Ctrl+C."
echo
while true; do
  caffeinate -i node main.mjs
  [ $? -eq 75 ] || break      # 75 = nová verzia programu, spustiť znova
  sleep 1
done
read -r -p "Program skončil – stlač Enter na zatvorenie."

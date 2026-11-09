#!/bin/bash
# 🪙 Krypto zber kurzov – dvojklik spustí, Ctrl+C (alebo zatvorenie okna) zastaví.
cd "$(dirname "$0")" || exit 1
if ! grep -q '^PULSESCORE_KEY=.' .env 2>/dev/null; then
  read -r -s -p "Vlož PulseScore API kľúč (nezobrazí sa) a stlač Enter: " K; echo
  [ -z "$K" ] && { echo "Kľúč je prázdny."; exit 1; }
  echo "PULSESCORE_KEY=$K" >> .env; chmod 600 .env
fi
if [ ! -x venv/bin/python ]; then
  echo "Prvé spustenie: pripravujem Python prostredie…"
  python3 -m venv venv || { echo "Chýba Python 3 – nainštaluj ho (python.org) a spusti znova."; exit 1; }
  ./venv/bin/pip install -q -r requirements.txt || exit 1
fi
echo "Zber beží. Mac sa počas neho neuspí. Zastavenie: Ctrl+C"
caffeinate -i ./venv/bin/python -m surebet.crypto_collect
read -r -p "Hotovo – stlač Enter na zatvorenie."

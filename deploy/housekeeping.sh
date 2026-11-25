#!/bin/bash
# Ohraničenie disku (surebet-server-housekeeping.timer, každú hodinu).
# 1) automaty: dumpy/screenshoty/záznamy max. 3 dni, LIMIT_MB na automat, rotácia *.log nad 20 MB.
# 2) služby (scanner, fortuna, tipos, receivery, brána): append-only *.jsonl a *.log nad LIMIT → jedna
#    kópia .1. Zapisy týchto súborov otvárajú súbor pri každom riadku (open "a"), preto premenovanie
#    počas behu nič nestratí; stavové JSON (sent.json, state.json, sites.json, ingest_status.json) sa
#    nedotýkame – rotujú sa len prípony .jsonl/.log.
#    shortcut: držaný popisovač (napr. receiver --record) by písal do premenovaného .1; --record sa v
#    nasadení nepoužíva, pri jeho zapnutí rotáciu vypni alebo zapisuj po riadkoch.
# Ostatné je ohraničené inde: Chromium --disk-cache-size, Inspector --retain-*, monitor history, journald.
set -euo pipefail
LIB="${SUREBET_LIB_DIR:-/var/lib/surebet-server}"
AUTOMAT="$LIB/automat"
LIMIT_MB="${SUREBET_AUTOMAT_LIMIT_MB:-200}"
JSONL_LIMIT_MB="${SUREBET_JSONL_LIMIT_MB:-50}"

rotate_append_only() {  # rotate_append_only ADRESÁR
  local dir="$1" f
  [ -d "$dir" ] || return 0
  for f in "$dir"/*.jsonl "$dir"/*.log; do
    [ -f "$f" ] || continue
    if [ "$(stat -c %s "$f")" -gt $((JSONL_LIMIT_MB * 1024 * 1024)) ]; then
      mv -f -- "$f" "$f.1"      # jedna kópia, ako pri logoch automatov
    fi
  done
}

for dir in "$LIB"/scanner "$LIB"/fortuna "$LIB"/tipos "$LIB"/gateway "$LIB"/receivers/*/; do
  rotate_append_only "$dir"
done

for dir in "$AUTOMAT"/*/; do
  if [ ! -d "$dir" ]; then continue; fi
  # diagnostické dumpy/screenshoty/záznamy: max. 3 dni a max. LIMIT_MB na automat (najstaršie preč)
  for sub in dumps shots record; do
    if [ -d "$dir$sub" ]; then find "$dir$sub" -type f -mtime +3 -delete; fi
  done
  while [ "$(du -sm "$dir" | cut -f1)" -gt "$LIMIT_MB" ]; do
    oldest=$(find "${dir}dumps" "${dir}shots" "${dir}record" -type f -printf '%T@ %p\n' 2>/dev/null | sort -n | head -n 1 | cut -d' ' -f2- || true)
    if [ -z "$oldest" ]; then break; fi
    rm -f -- "$oldest"
  done
  # logy automatu (fs.appendFile otvára súbor pri každom riadku) → rotácia premenovaním, ostáva jedna kópia .1
  for log in "$dir"*.log; do
    if [ -f "$log" ] && [ "$(stat -c %s "$log")" -gt $((20 * 1024 * 1024)) ]; then mv -f -- "$log" "$log.1"; fi
  done
done

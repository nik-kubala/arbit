#!/bin/bash
# Obnoví snímok produkčných systemd jednotiek a efektívnych pinov z proxmox2 do deploy/production/.
# Ťahá iba jednotky (*.service|socket|timer|target) a drop-iny (*.conf) – nikdy *.md, tajomstvá,
# EnvironmentFile obsah, databázy ani runtime dáta. Zdrojový kód sa nesynchronizuje týmto skriptom:
# vlastníctvo a postup sú v deploy/production/README.md.
set -euo pipefail
HOST=${1:-proxmox2}
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
ssh -T "$HOST" 'cd /etc/systemd/system && find surebet* -maxdepth 1 -type f \( -name "*.service" -o -name "*.socket" -o -name "*.timer" -o -name "*.target" -o -name "*.conf" \) -print0 | tar --null -T - -c' \
  | tar -x -C "$tmp"
# Jednotky nesmú niesť hodnoty tajomstiev (patria do /etc/surebet-server/secrets.env).
if grep -rIlE '^[^#].*((TOKEN|PASSWORD|PASSWD|SECRET|API_?KEY)=[^ $"]|://[^/ :@]+:[^/ @]+@)' "$tmp"; then
  echo "Jednotka obsahuje tajomstvo (hodnota alebo URL s heslom) – snímok sa nezapíše." >&2
  exit 1
fi
ssh -T "$HOST" 'for u in $(systemctl list-units --all --no-legend --plain "surebet*" | awk "{print \$1}" | sort); do
  printf "%s\t%s\t%s\t%s\n" "$u" "$(systemctl show -p ActiveState --value "$u")" \
    "$(systemctl show -p Environment --value "$u" | tr " " "\n" | sed -n "s/^PYTHONPATH=//p")" \
    "$(systemctl show -p ExecStart --value "$u" | sed -n "s/.*path=\([^ ;]*\).*/\1/p" | head -1)"
done' > "$tmp/effective.tsv"
[ -n "$(find "$tmp" -maxdepth 1 -name 'surebet*' -print -quit)" ] || { echo "Prázdny snímok – nezapisujem." >&2; exit 1; }
rm -rf .systemd-old
mv systemd .systemd-old
mkdir systemd
mv "$tmp"/surebet* systemd/ && rm -rf .systemd-old
mv "$tmp/effective.tsv" effective.tsv
chmod -R u+rwX,go+rX systemd
echo "systemd/: $(find systemd -type f | wc -l | tr -d ' ') súborov; effective.tsv: $(wc -l < effective.tsv | tr -d ' ') jednotiek"

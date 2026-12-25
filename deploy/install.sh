#!/bin/bash
# Príprava hostiteľa pre surebet-server (Debian 13 trixie, x86_64 alebo arm64). Root, idempotentné.
# Nezapína žiadnu službu, nespúšťa zber a nedotýka sa /opt/surebet-trial ani existujúcich nastavení.
#   --skip-apt    balíčky neinštaluj (už sú / test v kontajneri)
#   --skip-node   Node nesťahuj (test bez siete; automaty potom nebežia)
#   --firewall    pripraví nftables pravidlo: loopback porty surebet-servera len pre root a surebet-server
# Potom: surebet-release deploy REV TARBALL (z rozbaleného tarballu: deploy/bin/surebet-release).
set -euo pipefail
SKIP_APT=0; SKIP_NODE=0; FIREWALL=0
for a in "$@"; do
  case "$a" in
    --skip-apt) SKIP_APT=1 ;; --skip-node) SKIP_NODE=1 ;; --firewall) FIREWALL=1 ;;
    *) echo "Neznámy prepínač $a" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "Spusti ako root." >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
APP=surebet-server; ROOT=/opt/surebet-server; LIB=/var/lib/surebet-server; ETC=/etc/surebet-server
NODE_VER=v22.21.1
case "$(uname -m)" in   # SHA256 z https://nodejs.org/dist/v22.21.1/SHASUMS256.txt
  x86_64) NODE_ARCH=x64; NODE_SHA=680d3f30b24a7ff24b98db5e96f294c0070f8f9078df658da1bce1b9c9873c88 ;;
  aarch64) NODE_ARCH=arm64; NODE_SHA=e660365729b434af422bcd2e8e14228637ecf24a1de2cd7c916ad48f2a0521e1 ;;
  *) echo "Nepodporovaná architektúra $(uname -m)" >&2; exit 1 ;;
esac

# --- balíčky: Chromium z Debianu (podporuje --load-extension), Xvfb, VNC, Python 3 (trixie: 3.13) ---
if [ "$SKIP_APT" = 0 ]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends python3 python3-venv chromium xvfb xauth x11vnc \
    fonts-liberation fonts-dejavu-core curl ca-certificates xz-utils nftables
fi
python3 -c 'import sys; assert sys.version_info >= (3, 11), "potrebný Python >= 3.11, je " + sys.version'
for bin in curl flock runuser; do command -v "$bin" >/dev/null || { echo "Chýba $bin" >&2; exit 1; }; done

# --- používateľ služieb (bez shellu a bez domovského adresára mimo stavu) ---
id "$APP" >/dev/null 2>&1 || useradd --system --user-group --home-dir "$LIB" --no-create-home --shell /usr/sbin/nologin "$APP"

# --- adresáre: kód root (nemenný pre služby), stav surebet-server, konfigurácia root ---
install -d -m 0755 -o root -g root "$ROOT" "$ROOT/releases" "$ROOT/node"
install -d -m 0750 -o "$APP" -g "$APP" "$LIB"
for d in x11 locks gateway fortuna tipos scanner inspector monitor receivers receivers/bet365 receivers/tipsport \
         automat automat/bet365 automat/prematch profiles profiles/bet365 profiles/prematch profiles/tipsport-live vnc \
         bettracker bettracker-backups; do
  install -d -m 0700 -o "$APP" -g "$APP" "$LIB/$d"
done
install -d -m 0755 -o root -g root "$ROOT/extensions"
install -d -m 0750 -o root -g "$APP" "$ETC"

# --- Node 22 (pinovaná verzia, overený SHA256; mimo apt) ---
NODE_DIR="node-$NODE_VER-linux-$NODE_ARCH"
if [ "$SKIP_NODE" = 0 ] && [ ! -x "$ROOT/node/$NODE_DIR/bin/node" ]; then
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fsSL --retry 3 -o "$tmp/node.tar.xz" "https://nodejs.org/dist/$NODE_VER/$NODE_DIR.tar.xz"
  echo "$NODE_SHA  $tmp/node.tar.xz" | sha256sum -c --quiet -
  # Rozbaľ do dočasného adresára a prepni až po overení: prerušená inštalácia nesmie nechať
  # čiastočný $ROOT/node/$NODE_DIR (inak by ju opakované spustenie preskočilo).
  rm -rf "$ROOT/node/.$NODE_DIR.new"
  install -d -m 0755 "$ROOT/node/.$NODE_DIR.new"
  tar -xJf "$tmp/node.tar.xz" -C "$ROOT/node/.$NODE_DIR.new" --strip-components=1 --no-same-owner
  if [ ! -x "$ROOT/node/.$NODE_DIR.new/bin/node" ]; then
    rm -rf "$ROOT/node/.$NODE_DIR.new"
    echo "Node sa nepodarilo rozbaliť (chýba bin/node)." >&2; exit 1
  fi
  "$ROOT/node/.$NODE_DIR.new/bin/node" --version >/dev/null
  rm -rf "$ROOT/node/$NODE_DIR"
  mv "$ROOT/node/.$NODE_DIR.new" "$ROOT/node/$NODE_DIR"
  rm -rf "$tmp"; trap - EXIT
fi
if [ -x "$ROOT/node/$NODE_DIR/bin/node" ]; then ln -sfn "$NODE_DIR" "$ROOT/node/current"; fi

# --- konfigurácia: šablóny len ak chýbajú (nič existujúce sa neprepisuje) ---
for f in "$HERE"/env/*.env.example; do
  dst="$ETC/$(basename "$f" .example)"
  [ -e "$dst" ] || install -m 0600 -o root -g root "$f" "$dst"
done
if [ ! -e "$ETC/secrets.env" ]; then
  tok=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
  ( umask 077; printf '# Token uploadu automat → CDP brána (rovnaká hodnota pre obe premenné).\nCDP_INGEST_TOKEN=%s\nSUREBET_TOKEN=%s\n' "$tok" "$tok" > "$ETC/secrets.env" )
fi
if [ ! -e "$ETC/sources.conf" ]; then
  printf '# Zapnuté zdroje (surebetctl enable/disable). Po inštalácii je všetko vypnuté.\n' > "$ETC/sources.conf"
  chmod 0644 "$ETC/sources.conf"
fi

# --- voliteľný loopback firewall: atómová tabuľka inet surebet_server, výstupný hook (skuid je spoľahlivé) ---
if [ "$FIREWALL" = 1 ]; then
  uid=$(id -u "$APP")
  cat > "$ETC/firewall.nft.tmp" <<EOF
table inet surebet_server
delete table inet surebet_server
table inet surebet_server {
  chain output {
    type filter hook output priority 0; policy accept;
    oifname "lo" tcp dport { 5901-5903, 8765, 8770-8772, 8780, 8790, 9222, 9223 } meta skuid != { 0, $uid } reject with tcp reset
  }
}
EOF
  nft -c -f "$ETC/firewall.nft.tmp"
  mv "$ETC/firewall.nft.tmp" "$ETC/firewall.nft"
  echo "Firewall pripravený: po prvom nasadení systemctl enable --now surebet-server-firewall.service"
fi

echo "Hostiteľ pripravený. Ďalej: $HERE/bin/surebet-release deploy REV TARBALL  (docs/remote-server-deployment.md)"

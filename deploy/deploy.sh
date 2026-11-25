#!/bin/bash
# Lokálne: zabalí commit (git archive) a vypíše presné príkazy na nasadenie. Server nekontaktuje.
#   deploy/deploy.sh [REV]          REV = commit/vetva (predvolene HEAD)
# Necommitnuté zmeny sa do tarballu nedostanú – nasadzuje sa len commit.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
REV="$(git rev-parse --short=12 "${1:-HEAD}")"
OUT="${TMPDIR:-/tmp}/surebet-server-$REV.tgz"
git archive --format=tar.gz -o "$OUT" "$REV"
SHA=$(shasum -a 256 "$OUT" 2>/dev/null || sha256sum "$OUT"); SHA=${SHA%% *}
echo "Tarball: $OUT  ($(du -h "$OUT" | cut -f1), sha256 $SHA)"
cat <<CMD

# 1) prenos (HOST = ssh alias servera)
scp $OUT HOST:/root/surebet-server-$REV.tgz
ssh HOST "echo '$SHA  /root/surebet-server-$REV.tgz' | sha256sum -c -"

# 2) iba prvýkrát: príprava hostiteľa (balíčky, používateľ, adresáre, Node, šablóny v /etc/surebet-server)
#    rc=\$? pred rm -rf: neúspech install.sh sa nesmie zamaskovať uprataním dočasného adresára.
#    Apostrofy: \$(mktemp -d), \$d a \$? musí vyhodnotiť server, nie lokálny shell.
ssh HOST 'd=\$(mktemp -d) && tar -xzf /root/surebet-server-$REV.tgz -C \$d deploy && \$d/deploy/install.sh; rc=\$?; rm -rf \$d; exit \$rc'

# 3) nová verzia (offline testy na serveri; pri zlyhaní sa neaktivuje)
ssh HOST 'd=\$(mktemp -d) && tar -xzf /root/surebet-server-$REV.tgz -C \$d deploy && \$d/deploy/bin/surebet-release deploy $REV /root/surebet-server-$REV.tgz; rc=\$?; rm -rf \$d; exit \$rc'

# 4) stav / návrat
ssh HOST "surebetctl status"
ssh HOST "surebet-release rollback"
CMD

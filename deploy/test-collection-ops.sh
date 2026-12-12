#!/bin/bash
# Linux/systemd, root: overí prechod root → surebet-server bez zásahu do zberu.
set -euo pipefail
unit=${1:-$(dirname "$0")/systemd/surebet-server-collection-ops.service}
props=()
while IFS= read -r line; do
  case "$line" in
    User=*|Group=*|UMask=*|NoNewPrivileges=*|Private*=*|Protect*=*|*Capabilities=*|CapabilityBoundingSet=*|SystemCallFilter=*)
      props+=(-p "$line") ;;
  esac
done < "$unit"
uid=$(id -u surebet-server)
actual=$(systemd-run --quiet --wait --collect --pipe "${props[@]}" /bin/bash -ec '
  test "$(id -u)" = 0
  exec /usr/sbin/runuser -u surebet-server -- /usr/bin/id -u
')
[[ $uid != 0 && $actual == "$uid" ]]

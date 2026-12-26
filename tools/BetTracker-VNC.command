#!/bin/sh
set -eu

if [ "$#" -ne 0 ]; then
    printf '%s\n' 'Spúšťač BetTracker VNC neprijíma argumenty.' >&2
    exit 2
fi

printf '%s\n' 'Najprv sa prihláste do Inspectora a ručne spustite VNC.'

# S -f a ExitOnForwardFailure sa SSH vráti až po vytvorení vlastného tunela.
# Pri obsadenom porte nikdy neotvárame už existujúce spojenie.
export SSH_ASKPASS_REQUIRE=never
if ! /usr/bin/ssh -fnTax -S none \
    -o ControlMaster=no -o ControlPersist=no \
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no \
    -o ExitOnForwardFailure=yes -o ClearAllForwardings=no \
    -o GatewayPorts=no -o PermitLocalCommand=no \
    -o ConnectTimeout=10 -o ConnectionAttempts=1 -o SessionType=default \
    -o ServerAliveInterval=15 -o ServerAliveCountMax=2 \
    -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2 sleep 300 >/dev/null 2>&1
then
    printf '%s\n' 'SSH tunel sa nepodarilo vytvoriť. Skontrolujte prístup cez SSH a či je miestny port 5999 voľný.' >&2
    exit 1
fi

if ! /usr/bin/open vnc://127.0.0.1:5999 >/dev/null 2>&1; then
    printf '%s\n' 'VNC sa nepodarilo otvoriť. Skontrolujte aplikáciu Zdieľanie obrazovky.' >&2
    exit 1
fi

printf '%s\n' 'Na pripojenie cez tunel máte 300 sekúnd. Po skončení zatvorte Zdieľanie obrazovky.'

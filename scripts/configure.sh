#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
[ "$(uname -s)" = Linux ] || { echo "Run this on the Linux Docker host."; exit 1; }
[ -S /var/run/docker.sock ] || { echo "Local Docker socket missing."; exit 1; }
[ ! -e .env ] || { echo "Keeping existing .env. See README.md for updates."; exit 0; }
case "$PWD" in *[!A-Za-z0-9_./-]*) echo "Choose an absolute path without spaces or special characters."; exit 1;; esac
uid=$(id -u)
gid=$(id -g)
if [ "$uid" = 0 ]; then uid=1000; gid=1000; fi
if [ ! -d data ]; then
    mkdir data
    if [ "$(id -u)" = 0 ]; then chown "$uid:$gid" data; fi
fi
if [ "$(id -u)" = 0 ]; then
    chown root:root cdp-forward proxy_bridge.py tor/install tor/run
    chmod 755 cdp-forward proxy_bridge.py tor/install tor/run
elif [ "$(stat -c %u cdp-forward)" != 0 ] || [ ! -x cdp-forward ] ||
     [ "$(stat -c %u proxy_bridge.py)" != 0 ] || [ ! -x proxy_bridge.py ] ||
     [ "$(stat -c %u tor/install)" != 0 ] || [ ! -x tor/install ] ||
     [ "$(stat -c %u tor/run)" != 0 ] || [ ! -x tor/run ]; then
    echo "Run sudo chown root:root cdp-forward proxy_bridge.py tor/install tor/run && sudo chmod 755 cdp-forward proxy_bridge.py tor/install tor/run and retry."
    exit 1
fi
password=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
[ "${#password}" = 48 ] || exit 1
set -C
cat >.env <<EOF
Z_ROOT=$PWD
Z_UID=$uid
Z_GID=$gid
Z_DOCKER_GID=$(stat -c %g /var/run/docker.sock)
ENDLESS_USER=admin
ENDLESS_PASSWORD=$password
ENDLESS_PORT=8790
Z_FIRST_PORT=23100
Z_RESTORE=1
Z_WATCH_INTERVAL=60
EOF
echo "Configuration saved in .env (mode 600). Keep the password private."

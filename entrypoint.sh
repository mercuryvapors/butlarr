#!/bin/sh
# Prepare /config, then run Butlarr as PUID:PGID (not root).
set -e

mkdir -p /config

# First start: give the user a config to edit from the web UI.
if [ ! -f /config/config.yaml ]; then
    cp /app/config.example.yaml /config/config.yaml
    echo "Created /config/config.yaml from the example"
fi

if [ "$(id -u)" = "0" ]; then
    # Docker creates a missing appdata folder as root; hand it to the app user.
    if [ "$(stat -c %u /config)" != "$PUID" ] || [ "$(stat -c %u /config/config.yaml)" != "$PUID" ]; then
        chown -R "$PUID:$PGID" /config
    fi
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
        python /app/butlarr.py "$@"
fi

exec python /app/butlarr.py "$@"

#!/bin/sh
set -e

if [ "$(id -u)" = "0" ]; then
    TARGET_UID="${PUID:-}"
    TARGET_GID="${PGID:-}"

    if [ -z "$TARGET_UID" ] || [ -z "$TARGET_GID" ]; then
        if [ -f /app/config.yaml ]; then
            TARGET_UID="${TARGET_UID:-$(stat -c '%u' /app/config.yaml)}"
            TARGET_GID="${TARGET_GID:-$(stat -c '%g' /app/config.yaml)}"
        elif [ -d /config ]; then
            TARGET_UID="${TARGET_UID:-$(stat -c '%u' /config)}"
            TARGET_GID="${TARGET_GID:-$(stat -c '%g' /config)}"
        else
            TARGET_UID="${TARGET_UID:-1000}"
            TARGET_GID="${TARGET_GID:-1000}"
        fi
    fi

    if [ "$TARGET_UID" = "0" ]; then
        exec "$@"
    fi

    groupmod -o -g "$TARGET_GID" prerollarr >/dev/null 2>&1 || true
    usermod -o -u "$TARGET_UID" prerollarr >/dev/null 2>&1 || true
    chown -R prerollarr:prerollarr /app /config >/dev/null 2>&1 || true

    exec setpriv --reuid="$TARGET_UID" --regid="$TARGET_GID" --init-groups "$@"
fi

exec "$@"

#!/bin/sh
# The `music-scout` operator CLI (`docker exec music-scout music-scout ...` and the image
# HEALTHCHECK). `docker exec` starts as root; run as the app account instead so
# anything the CLI writes under the state dir stays owned by PUID:PGID.
set -eu

if [ "$(id -u)" = "0" ] && [ "${PUID:-1000}" != "0" ]; then
    exec su-exec music-scout python3 -m music_scout.cli "$@"
fi
exec python3 -m music_scout.cli "$@"

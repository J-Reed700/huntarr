#!/bin/sh
# The `huntarr` operator CLI (`docker exec huntarr huntarr ...` and the image
# HEALTHCHECK). `docker exec` starts as root; run as the app account instead so
# anything the CLI writes under the state dir stays owned by PUID:PGID.
set -eu

if [ "$(id -u)" = "0" ] && [ "${PUID:-1000}" != "0" ]; then
    exec su-exec huntarr python3 -m huntarr.cli "$@"
fi
exec python3 -m huntarr.cli "$@"

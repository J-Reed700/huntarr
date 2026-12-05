#!/bin/sh
# Container entrypoint. Starts as root only long enough to give the `huntarr`
# account the operator's PUID/PGID, hand it the state directory and any mounted
# Docker socket, then execs the command unprivileged so it stays PID 1.
#
#   PUID / PGID   numeric ids huntarr runs as (default 1000:1000)
#   PUID=0        opt out: keep running as root (logged as a warning)
#
# A container started as a non-root user (compose `user:`) skips all of this.
# The music library and every other mount are never chowned.
set -eu

log() { printf 'huntarr-entrypoint: %s\n' "$*" >&2; }

if [ "$(id -u)" != "0" ]; then
    exec "$@"
fi

require_id() {
    case "$2" in
        '' | *[!0-9]*)
            log "$1='$2' is not a numeric id; refusing to start"
            exit 64
            ;;
    esac
}
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
require_id PUID "$PUID"
require_id PGID "$PGID"

if [ "$PUID" = "0" ]; then
    log "WARNING: PUID=0 keeps huntarr running as root, with root access to every mount and the Docker socket; set PUID/PGID to an unprivileged host user."
    exec "$@"
fi

STATE_DIR="${HUNTARR_STATE_DIR:-${HUNTER_STATE_DIR:-/state}}"
MUSIC_ROOT="${HUNTARR_MUSIC_ROOT:-${HUNTER_MUSIC_ROOT:-/music}}"
DOCKER_SOCK="${DOCKER_SOCK:-/var/run/docker.sock}"

# Re-number the build-time account in place (like usermod/groupmod -o).
if [ "$(id -u huntarr)" != "$PUID" ] || [ "$(id -g huntarr)" != "$PGID" ]; then
    sed -i "s/^huntarr:x:[0-9]*:[0-9]*:/huntarr:x:${PUID}:${PGID}:/" /etc/passwd
    sed -i "s/^huntarr:x:[0-9]*:/huntarr:x:${PGID}:/" /etc/group
fi

# The Docker API is root-equivalent: membership in the socket's group is the
# only extra privilege huntarr gets, and only when the socket is mounted.
if [ -S "$DOCKER_SOCK" ]; then
    sock_gid="$(stat -c %g "$DOCKER_SOCK")"
    sock_group="$(awk -F: -v gid="$sock_gid" '$3 == gid { print $1; exit }' /etc/group)"
    if [ -z "$sock_group" ]; then
        sock_group="dockersock${sock_gid}"
        addgroup -S -g "$sock_gid" "$sock_group"
    fi
    case " $(id -G huntarr) " in
        *" $sock_gid "*) ;;
        *) addgroup huntarr "$sock_group" ;;
    esac
fi

# Hand over only what is not already owned: no symlink following (-h), no
# crossing into other mounts (-xdev), and never into the music library.
own_tree() {
    find "$1" -xdev -path "$MUSIC_ROOT" -prune -o \
        \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown -h "$PUID:$PGID" {} + ||
        log "WARNING: could not give every file under $1 to $PUID:$PGID; fix its ownership on the host if huntarr cannot write there"
}
mkdir -p "$STATE_DIR"
own_tree "$STATE_DIR"
own_tree /home/huntarr

# su-exec by user name keeps the supplementary groups (the socket group above).
exec su-exec huntarr "$@"

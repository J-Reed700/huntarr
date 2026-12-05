#!/bin/sh
# Container entrypoint. Starts as root only long enough to give the `huntarr`
# account the operator's PUID/PGID, hand it the state directory, add it to the
# groups the container was given (the Docker socket's group, compose
# `group_add`), then execs the command unprivileged so it stays PID 1.
#
#   PUID / PGID   numeric ids huntarr runs as (default 1000:1000)
#   PUID=0        keep running as root: right under rootless Docker (container
#                 root is the unprivileged host user), discouraged otherwise
#
# A container started as a non-root user (compose `user:`) skips all of this;
# so must a read-only root filesystem, which cannot take /etc changes.
# The music library and every other mount are never chowned.
set -eu

log() { printf 'huntarr-entrypoint: %s\n' "$*" >&2; }

if [ "$(id -u)" != "0" ]; then
    exec "$@"
fi

# Plain decimal only: "00" would slip past the PUID=0 check below and still be root.
require_id() {
    case "$2" in
        '' | *[!0-9]* | 0?*)
            log "$1='$2' is not a plain decimal id (digits, no leading zero); refusing to start"
            exit 64
            ;;
    esac
}
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
require_id PUID "$PUID"
require_id PGID "$PGID"

if [ "$PUID" = "0" ]; then
    log "WARNING: PUID=0 keeps huntarr running as root. That is right under rootless Docker, where container root is your unprivileged host user; under rootful Docker it is host root, with root access to every mount and the Docker socket, so set PUID/PGID to an unprivileged host user."
    exec "$@"
fi
if [ "$PGID" = "0" ]; then
    log "WARNING: PGID=0 gives huntarr the root group's access to every mount; set PGID to an unprivileged host group."
fi

STATE_DIR="${HUNTARR_STATE_DIR:-${HUNTER_STATE_DIR:-/state}}"
MUSIC_ROOT="${HUNTARR_MUSIC_ROOT:-${HUNTER_MUSIC_ROOT:-/music}}"
BEETS_DB="${HUNTARR_BEETS_DB:-${HUNTER_BEETS_DB:-/beets/musiclibrary.db}}"
DOCKER_SOCK="${DOCKER_SOCK:-/var/run/docker.sock}"

# Re-number the build-time account in place (like usermod/groupmod -o).
if [ "$(id -u huntarr)" != "$PUID" ] || [ "$(id -g huntarr)" != "$PGID" ]; then
    sed -i "s/^huntarr:x:[0-9]*:[0-9]*:/huntarr:x:${PUID}:${PGID}:/" /etc/passwd
    sed -i "s/^huntarr:x:[0-9]*:/huntarr:x:${PGID}:/" /etc/group
fi

# Add huntarr to the group with id $1, creating it as "$2$1" if no group has that
# id. A failure (read-only root filesystem) is logged, not fatal.
join_gid() {
    case " $(id -G huntarr) " in *" $1 "*) return 0 ;; esac
    name="$(awk -F: -v gid="$1" '$3 == gid { print $1; exit }' /etc/group)"
    if [ -z "$name" ]; then
        name="$2$1"
        addgroup -S -g "$1" "$name" || name=""
    fi
    if [ -z "$name" ] || ! addgroup huntarr "$name"; then
        log "WARNING: cannot add huntarr to group $1 (read-only root filesystem?); what that group grants stays out of reach. Use compose user: and group_add instead (see README)."
    fi
}

# The Docker API is root-equivalent: membership in the socket's group is the
# only extra privilege huntarr gets, and only when the socket is mounted.
if [ -S "$DOCKER_SOCK" ]; then
    sock_stat="$(stat -c '%g %A' "$DOCKER_SOCK")"
    sock_gid="${sock_stat%% *}"
    case "${sock_stat#* }" in
        ????????w*)
            ;;  # world-writable: huntarr can connect without joining anything
        ?????w*)
            if [ "$sock_gid" = "0" ] && [ "$PGID" != "0" ]; then
                log "WARNING: $DOCKER_SOCK belongs to group 0; huntarr joins group root for Docker access"
            fi
            join_gid "$sock_gid" dockersock
            ;;
        *)
            log "WARNING: $DOCKER_SOCK is not group- or world-writable, so no group gives access; the Docker integration stays off. Use a socket proxy, or PUID=0 under rootless Docker (see README)."
            ;;
    esac
fi

# Supplementary groups the container was started with (compose `group_add`).
# su-exec would drop them, so make them huntarr's own. Root's own groups in the
# image (wheel, disk, ...) are not passed on, and a group_add gid among them
# cannot be told apart from them, so those are listed in the log.
root_groups=" $(id -G root) "
not_passed=""
for gid in $(id -G); do
    case "$root_groups" in
        *" $gid "*) not_passed="$not_passed $gid" ;;
        *) join_gid "$gid" extra ;;
    esac
done
if [ -n "$not_passed" ]; then
    log "not passing root's own groups (${not_passed# }) on to huntarr; a compose group_add gid among them is ignored"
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
own_tree "$(awk -F: '$1 == "huntarr" { print $6 }' /etc/passwd)"

# huntarr opens the beets library read-only, but SQLite still creates the
# database's -shm/-wal files beside it, so the directory must be writable.
beets_dir="$(dirname "$BEETS_DB")"
if [ -d "$beets_dir" ] && ! su-exec huntarr test -w "$beets_dir"; then
    log "WARNING: $beets_dir is not writable by $PUID:$PGID; SQLite cannot create the beets database's -shm/-wal files there, so library reads may fail. Make the directory writable by that user on the host."
fi

# su-exec by user name keeps the supplementary groups joined above.
exec su-exec huntarr "$@"

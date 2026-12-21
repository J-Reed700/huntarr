#!/bin/sh
# Container entrypoint. Starts as root only long enough to give the `music-scout`
# account the operator's PUID/PGID, hand it the state directory, add it to the
# groups the container was given (the Docker socket's group, compose
# `group_add`), then execs the command unprivileged so it stays PID 1.
#
#   PUID / PGID   numeric ids music-scout runs as (default 1000:1000)
#   PUID=0        keep running as root: right under rootless Docker (container
#                 root is the unprivileged host user), discouraged otherwise
#
# A container started as a non-root user (compose `user:`) skips all of this;
# so must a read-only root filesystem, which cannot take /etc changes.
# Only the state directory and music-scout's home are chowned, and inside them no
# other filesystem (find -xdev), no bind mount or volume mounted below them
# (/proc/self/mountinfo), and never the music library.
set -eu

log() { printf 'music-scout-entrypoint: %s\n' "$*" >&2; }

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
    log "WARNING: PUID=0 keeps music-scout running as root. That is right under rootless Docker, where container root is your unprivileged host user; under rootful Docker it is host root, with root access to every mount and the Docker socket, so set PUID/PGID to an unprivileged host user."
    exec "$@"
fi
if [ "$PGID" = "0" ]; then
    log "WARNING: PGID=0 gives music-scout the root group's access to every mount; set PGID to an unprivileged host group."
fi

STATE_DIR="${MUSIC_SCOUT_STATE_DIR:-/state}"
MUSIC_ROOT="${MUSIC_SCOUT_MUSIC_ROOT:-/music}"
BEETS_DB="${MUSIC_SCOUT_BEETS_DB:-/beets/musiclibrary.db}"
DOCKER_SOCK="${DOCKER_SOCK:-/var/run/docker.sock}"

# Re-number the build-time account in place (like usermod/groupmod -o).
if [ "$(id -u music-scout)" != "$PUID" ] || [ "$(id -g music-scout)" != "$PGID" ]; then
    if ! {
        sed -i "s/^music-scout:x:[0-9]*:[0-9]*:/music-scout:x:${PUID}:${PGID}:/" /etc/passwd &&
            sed -i "s/^music-scout:x:[0-9]*:/music-scout:x:${PGID}:/" /etc/group
    }; then
        log "cannot give music-scout $PUID:$PGID: /etc is read-only; use compose user: instead (see README)"
        exit 1
    fi
fi

# Add music-scout to the group with id $1, creating it as "$2$1" if no group has that
# id; $3 says what for. A failure (read-only root filesystem) is logged, not fatal.
join_gid() {
    case " $(id -G music-scout) " in *" $1 "*) return 0 ;; esac
    if [ "$1" = "0" ]; then
        log "WARNING: music-scout joins group root (gid 0) $3, and with it the root group's access to every mount"
    fi
    name="$(awk -F: -v gid="$1" '$3 == gid { print $1; exit }' /etc/group)"
    if [ -z "$name" ]; then
        name="$2$1"
        addgroup -S -g "$1" "$name" || name=""
    fi
    if [ -z "$name" ] || ! addgroup music-scout "$name"; then
        log "WARNING: cannot add music-scout to group $1 (read-only root filesystem?); what that group grants stays out of reach. Use compose user: and group_add instead (see README)."
    fi
}

# The Docker API is root-equivalent: membership in the socket's group is the
# only extra privilege music-scout gets, and only when the socket is mounted.
if [ -S "$DOCKER_SOCK" ]; then
    sock_stat="$(stat -c '%g %A' "$DOCKER_SOCK")"
    sock_gid="${sock_stat%% *}"
    case "${sock_stat#* }" in
        ????????w*)
            ;;  # world-writable: music-scout can connect without joining anything
        ?????w*)
            join_gid "$sock_gid" dockersock "for Docker access ($DOCKER_SOCK belongs to it)"
            ;;
        *)
            log "WARNING: $DOCKER_SOCK is not group- or world-writable, so no group gives access; the Docker integration stays off. Use a socket proxy, or PUID=0 under rootless Docker (see README)."
            ;;
    esac
fi

# Supplementary groups the container was started with (compose `group_add`).
# su-exec would drop them, so make them music-scout's own. Docker gives root its own
# groups too: its primary gid and every image group that lists it, once per
# group (on Alpine 0 0 1 2 3 4 6 10 11 20 26 27), and adds the group_add gids
# without de-duplicating, so a group_add gid root already has is listed once
# more. What the kernel's list (/proc/self/status; busybox `id -G` hides any
# repeat of the egid 0) holds beyond root's own is passed on. Where that repeat
# cannot be seen, such a gid is dropped: under a runtime that de-duplicates the
# list, and when compose `user:` names a group ("0:G"), for which Docker gives
# root G and none of its image groups.
extra_gids() {
    awk -F: -v primary="$(id -g root)" '
        BEGIN { own[primary]++ }
        FILENAME == ARGV[1] { n = split($4, m, ","); for (i = 1; i <= n; i++) if (m[i] == "root") { own[$3]++; break }; next }
        $1 == "Groups" { n = split($2, g, " "); for (i = 1; i <= n; i++) if (own[g[i]]-- <= 0) print g[i] }
    ' /etc/group /proc/self/status
}
for gid in $(extra_gids); do
    join_gid "$gid" extra "because the container gave it to root (compose group_add or user:)"
done

# awk helpers: unescape(s, nl) decodes /proc/self/mountinfo's octal escapes,
# writing a newline as nl; glob(s) quotes a path as a find -path pattern that
# matches only that path ([ ] * ? \ escaped; a newline, which no line of output
# can hold, as ?).
AWK_PATHS='
function unescape(s, nl,   out, i, c) {
    out = ""
    while ((i = index(s, "\\")) > 0) {
        c = substr(s, i + 1, 3)
        out = out substr(s, 1, i - 1)
        if (c == "040") out = out " "
        else if (c == "011") out = out "\t"
        else if (c == "012") out = out nl
        else if (c == "134") out = out "\\"
        else out = out "\\" c
        s = substr(s, i + 4)
    }
    return out s
}
function glob(s,   out, i, ch) {
    out = ""
    for (i = 1; i <= length(s); i++) {
        ch = substr(s, i, 1)
        if (ch == "\n") ch = "?"
        else if (index("[]*?\\", ch)) ch = "\\" ch
        out = out ch
    }
    return out
}'

# For each mount point strictly below directory $1, two lines: the path as the
# log shows it, then as a find -path pattern. Without a mountinfo awk says so,
# and there are no lines.
nested_mounts() {
    top="$1/" awk "$AWK_PATHS"'
        { m = unescape($5, "\n") }
        index(m, ENVIRON["top"]) == 1 && !seen[m]++ { print unescape($5, "\\012"); print glob(m) }
    ' /proc/self/mountinfo
}

# Absolute path $1 made canonical, as mountinfo lists mount points; nothing for a
# relative or unresolvable one. musl's realpath keeps a leading // ("//home/.."
# gives "//"), which POSIX leaves implementation-defined; on Linux it is /.
canonical() {
    case "$1" in /*) ;; *) return 0 ;; esac
    path="$(realpath "$1" 2>/dev/null)" || return 0
    case "$path" in //*) path="${path#/}" ;; esac
    printf '%s\n' "$path"
}

# The walks below run on canonical paths, so the library is pruned by its own.
music="$(canonical "$MUSIC_ROOT")"
music_pattern="$(path="${music:-$MUSIC_ROOT}" awk "$AWK_PATHS"' BEGIN { print glob(ENVIRON["path"]) }')"

# Hand directory $1 to PUID:PGID: only what is not already theirs, without
# following symlinks (-h) or entering another filesystem (-xdev), the music
# library, or a bind mount or volume mounted below $1 (those share the host
# filesystem's device, so -xdev alone would enter them). Returns 1, walking
# nothing, unless $1 is an absolute path to a directory other than /.
own_tree() {
    dir="$(canonical "$1")"
    [ -d "$dir" ] && [ "$dir" != "/" ] || return 1
    set -- "$dir" -xdev -path "$music_pattern" -prune
    while IFS= read -r shown && IFS= read -r pattern; do
        log "not chowning nested mount $shown; chown it on the host if music-scout must write there"
        set -- "$@" -o -path "$pattern" -prune
    done <<EOF
$(nested_mounts "$dir")
EOF
    find "$@" -o \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown -h "$PUID:$PGID" {} + ||
        log "WARNING: could not give every file under $dir to $PUID:$PGID; fix its ownership on the host if music-scout cannot write there"
}
mkdir -p "$STATE_DIR"
own_tree "$STATE_DIR" ||
    log "WARNING: the state directory ($STATE_DIR) is not an absolute path to a directory other than /; not handing it to $PUID:$PGID"
home="$(awk -F: '$1 == "music-scout" { print $6 }' /etc/passwd)"
own_tree "$home" || log "WARNING: music-scout has no usable home ($home)"

# music-scout opens the beets library read-only, but SQLite still creates the
# database's -shm/-wal files beside it, so the directory must be writable.
beets_dir="$(dirname "$BEETS_DB")"
if [ -d "$beets_dir" ] && ! su-exec music-scout test -w "$beets_dir"; then
    log "WARNING: $beets_dir is not writable by $PUID:$PGID; SQLite cannot create the beets database's -shm/-wal files there, so library reads may fail. Make the directory writable by that user on the host."
fi

# su-exec by user name keeps the supplementary groups joined above.
exec su-exec music-scout "$@"

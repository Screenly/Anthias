#!/bin/sh
# Prepare the data directory before redis-server reads it.
#
# 1. Carry an older image's append-only file over into dump.rdb.
#
# Devices that ran an older image persisted through an append-only file
# in appendonlydir/, with dump.rdb only a periodic snapshot beside it.
# This image runs with appendonly off (see Dockerfile.redis.j2), and
# then redis-server ignores appendonlydir/ and loads dump.rdb alone.
# Anything written after the old image's last snapshot would be lost on
# upgrade: after a power cut, or when the telemetry device_id was
# written less than an hour before, dump.rdb is stale or missing and
# the device_id is only in the AOF.
#
# So, while the AOF has changed since it was last carried over, a
# private redis-server loads it (appendonly on, no TCP port, a unix
# socket only this script knows), SAVEs it to dump.rdb and exits. The
# AOF holds every write the old image took, so its dataset supersedes
# whatever dump.rdb had. A marker file records the carry-over; an AOF
# touched after it (a rollback to the older image wrote to it) is
# carried over again on the next start. appendonlydir/ itself is left
# in place so that a rollback still finds its data.
#
# If the carry-over fails, Redis starts from dump.rdb as it is, and the
# next start tries again.
#
# 2. Move a damaged RDB snapshot aside.
#
# redis-server writes a snapshot to a temporary file and renames it into
# place, so a power cut leaves either the old snapshot or the new one.
# A failing card can still hand back a damaged one, and Redis treats
# that as fatal at startup ("Short read or OOM loading DB"). `restart:
# always` then puts it straight back into the same failure, and the
# player stays down for good: celery cannot reach its broker, the splash
# page returns 500 and the viewer stops following the playlist.
#
# Every start is checked, which costs milliseconds on a snapshot this
# small. A damaged snapshot is moved to dump.rdb.corrupt, replacing any
# earlier one so repeated failures cannot fill a small card, and Redis
# starts with an empty dataset. Everything a player keeps in Redis can
# be rebuilt; a Redis that never starts takes the whole player down.
set -u

data_dir=/var/lib/redis
previous=
for argument in "$@"; do
    if [ "$previous" = '--dir' ]; then
        data_dir=$argument
    fi
    previous=$argument
done

snapshot="$data_dir/dump.rdb"
aof_dir="$data_dir/appendonlydir"
manifest="$aof_dir/appendonly.aof.manifest"
marker="$data_dir/appendonly.migrated"

# How long the private redis-server may take to load the AOF, in tenths
# of a second. An AOF on a player is small; this only bounds a hang.
load_timeout=${REDIS_AOF_MIGRATION_TIMEOUT:-600}

log() {
    echo "redis-entrypoint: $*"
}

aof_needs_migration() {
    [ -f "$manifest" ] || return 1
    [ -f "$marker" ] || return 0
    [ -n "$(find "$aof_dir" -type f -newer "$marker" | head -n 1)" ]
}

migrate_aof() {
    if ! redis-check-aof "$manifest" >/dev/null 2>&1; then
        log 'the append-only file is damaged; truncating it at the first bad record'
        echo y | redis-check-aof --fix "$manifest" >/dev/null 2>&1
    fi

    # Write the marker before the snapshot. A snapshot without a marker
    # would have a later start carry this AOF over again, on top of
    # whatever was written since.
    if ! touch "$marker"; then
        log 'could not write the migration marker'
        return 1
    fi

    if ! socket_dir=$(mktemp -d); then
        rm -f "$marker"
        return 1
    fi
    socket="$socket_dir/redis.sock"
    redis-server \
        --dir "$data_dir" \
        --appendonly yes \
        --save '' \
        --port 0 \
        --unixsocket "$socket" \
        --unixsocketperm 700 \
        >"$socket_dir/redis.log" 2>&1 &
    pid=$!

    status=1
    waited=0
    while [ "$waited" -lt "$load_timeout" ]; do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        if [ "$(redis-cli -s "$socket" PING 2>/dev/null)" = 'PONG' ]; then
            if [ "$(redis-cli -s "$socket" SAVE 2>/dev/null)" = 'OK' ]; then
                status=0
            fi
            break
        fi
        sleep 0.1
        waited=$((waited + 1))
    done

    if [ "$status" -ne 0 ]; then
        sed 's/^/redis-entrypoint: redis-server: /' "$socket_dir/redis.log"
    fi
    redis-cli -s "$socket" SHUTDOWN NOSAVE >/dev/null 2>&1 || kill "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    rm -rf "$socket_dir"
    if [ "$status" -ne 0 ]; then
        rm -f "$marker"
        return 1
    fi
    # Loading may have rewritten the AOF; stamp the marker after it.
    touch "$marker"
}

if aof_needs_migration; then
    log 'carrying the append-only file over into the RDB snapshot'
    if migrate_aof; then
        log 'carried the append-only file over into the RDB snapshot'
    else
        log 'could not carry the append-only file over; starting from the RDB snapshot as it is'
    fi
fi

if [ -f "$snapshot" ] && ! redis-check-rdb "$snapshot" >/dev/null 2>&1; then
    log 'the RDB snapshot is damaged; moving it aside and starting with an empty dataset'
    if ! mv -f "$snapshot" "$snapshot.corrupt"; then
        log 'could not move the damaged RDB snapshot aside'
        exit 1
    fi
fi

exec "$@"

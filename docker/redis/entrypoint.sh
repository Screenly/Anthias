#!/bin/sh
# Move a damaged RDB snapshot aside before Redis reads it.
#
# Redis persists only through dump.rdb (see Dockerfile.redis.j2), which
# it writes to a temporary file and renames into place, so a power cut
# leaves either the old snapshot or the new one. A failing card can
# still hand back a damaged one, and Redis treats that as fatal at
# startup ("Short read or OOM loading DB"). `restart: always` then puts
# it straight back into the same failure, and the player stays down for
# good: celery cannot reach its broker, the splash page returns 500 and
# the viewer stops following the playlist.
#
# Every start is checked, which costs milliseconds on a snapshot this
# small. A damaged snapshot is moved to dump.rdb.corrupt, replacing any
# earlier one so repeated failures cannot fill a small card, and Redis
# starts with an empty dataset. Everything a player keeps in Redis can
# be rebuilt; a Redis that never starts takes the whole player down.
#
# Devices that ran an older image also have an appendonlydir/ from when
# Redis persisted through an append-only file. Redis ignores it with
# appendonly off, and it is left in place so that rolling back to that
# image still finds its data.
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

log() {
    echo "redis-entrypoint: $*"
}

if [ -f "$snapshot" ] && ! redis-check-rdb "$snapshot" >/dev/null 2>&1; then
    log 'the RDB snapshot is damaged; moving it aside and starting with an empty dataset'
    if ! mv -f "$snapshot" "$snapshot.corrupt"; then
        log 'could not move the damaged RDB snapshot aside'
        exit 1
    fi
fi

exec "$@"

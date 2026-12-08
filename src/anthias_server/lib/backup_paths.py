"""Which members of a backup archive belong to the Anthias runtime.

This is the pure-Python implementation. ``anthias_native.backup`` (Rust,
``rust/anthias_native/src/backup.rs``) implements the same two functions
and is what ``backup_helper`` uses unless ``ANTHIAS_NATIVE_DISABLE``
switches it off (see ``anthias_common.native``). The backup test suite
runs against both, so they must stay identical.

Only the checks that need nothing but the member name live here. The
member type and the ``realpath`` confinement check need the ``TarInfo``
and the filesystem: ``backup_helper._safe_tar_member`` does them for the
Python restore, and ``anthias_native.backup.extract`` for the Rust one.

The runtime is exactly two things: a config directory and a media
store. Backup and restore work off a *whitelist* of what belongs in
them — a backup ships only these, and a restore writes only these.
Anything else that happens to sit under the config dir (SSL keys the
operator installed, a Caddyfile, the playback-stats log, or a file a
crafted archive tries to smuggle in) is not runtime state, so it is
neither shipped nor restored. Whitelisting rather than blacklisting is
deliberate: we do not try to enumerate every dangerous file (SSH keys
and the like), we simply refuse everything we do not positively
recognise as ours.
"""

CONFIG_DIRS = ('.anthias', '.screenly')
ASSET_DIRS = ('anthias_assets', 'screenly_assets')

# The database files under the config dir, current and legacy names.
DB_FILES = ('anthias.db', 'screenly.db')

# The files the runtime keeps directly under the config dir: the
# settings file, the metadata database, and the default-asset manifest,
# under both the current and legacy names.
CONFIG_FILES = frozenset(
    {
        'anthias.conf',
        'default_assets.yml',
        'screenly.conf',
        *DB_FILES,
    }
)
# SQLite's per-database sidecars. Never shipped and never restored: see
# ``backup_helper._DB_SIDECAR_SUFFIXES`` for why.
DB_SIDECAR_SUFFIXES = ('-wal', '-shm', '-journal')

# Sub-directories of the config dir that are part of the runtime — the
# django-dbbackup dumps (and their metadata sidecars) live here.
CONFIG_SUBTREES = ('backups',)


def is_runtime_member(name: str) -> bool:
    """True if a tar member is part of the Anthias runtime.

    The whitelist both directions run through:

    * the config dir itself, its known files (see ``CONFIG_FILES``),
      and its runtime sub-trees (see ``CONFIG_SUBTREES``);
    * the media store and any asset beneath it.

    Everything else — keys, logs, a Caddyfile, an atomic-write sidecar,
    a path a hostile archive invents — is not ours and returns False.
    Path confinement to the extraction root is enforced separately by
    ``is_safe_member_name`` and ``backup_helper._safe_tar_member``.
    """
    parts = name.replace('\\', '/').strip('/').split('/')
    if not parts or parts == ['']:
        return False
    top, rest = parts[0], parts[1:]
    if top in ASSET_DIRS:
        # The media store holds arbitrary user files; the whole subtree
        # is runtime state.
        return True
    if top in CONFIG_DIRS:
        if not rest:
            return True  # the config directory entry itself
        if len(rest) == 1 and rest[0] in CONFIG_FILES:
            return True
        return rest[0] in CONFIG_SUBTREES
    return False


def is_safe_member_name(name: str) -> bool:
    """The name-only half of the restore-time safety check.

    Rejects:
      - empty and absolute names, and names with a NUL byte (no file
        can have one, so writing it would fail half way through)
      - any empty or '..' path component (parent traversal; this also
        rejects a leading backslash and doubled separators)
      - anything that is not runtime state (see ``is_runtime_member``);
        this whitelist is what keeps keys, logs and stray files out
    """
    if not name or name.startswith('/') or '\x00' in name:
        return False
    parts = name.replace('\\', '/').split('/')
    if any(p in ('', '..') for p in parts):
        return False
    return is_runtime_member(name)


def _parts(name: str) -> list[str]:
    return name.replace('\\', '/').strip('/').split('/')


def is_db_file(name: str) -> bool:
    """True for a member that is a database directly under a config dir."""
    parts = _parts(name)
    return len(parts) == 2 and parts[0] in CONFIG_DIRS and parts[1] in DB_FILES


def is_db_sidecar(name: str) -> bool:
    """True for a ``-wal`` / ``-shm`` / ``-journal`` member.

    Only the sidecars of the database itself, i.e. directly under a
    config dir. A media-store file that merely shares the name is user
    content and must still be restored.
    """
    parts = _parts(name)
    return (
        len(parts) == 2
        and parts[0] in CONFIG_DIRS
        and any(
            parts[1] == db_file + suffix
            for db_file in DB_FILES
            for suffix in DB_SIDECAR_SUFFIXES
        )
    )


def is_asset_member(name: str) -> bool:
    """True for a member that lives inside the media store."""
    parts = _parts(name)
    return len(parts) > 1 and parts[0] in ASSET_DIRS

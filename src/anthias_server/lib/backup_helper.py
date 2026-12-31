import asyncio
import gzip
import io
import json
import logging
import os
import sqlite3
import stat
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
import zlib
from collections.abc import AsyncGenerator, Callable, Collection, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from os import getenv, listdir, makedirs, path, remove
from typing import Any, Protocol

from django.utils.translation import gettext as _

from anthias_common import native
from anthias_common.utils import STAGED_UPLOAD_DIR
from anthias_common.version import get_anthias_release
from anthias_server.lib import backup_paths

logger = logging.getLogger(__name__)

directories = ['.anthias', 'anthias_assets']

# Tarballs created by older releases used these top-level entry names.
# Recognise them so users can still restore pre-rename backups.
legacy_directories = ['.screenly', 'screenly_assets']

_CONFIG_DIRS = backup_paths.CONFIG_DIRS
_ASSET_DIRS = backup_paths.ASSET_DIRS
_DB_FILES = backup_paths.DB_FILES

# SQLite's per-database sidecars. These are NOT runtime state: they are
# the tail of the write-ahead log and its shared-memory index, both only
# meaningful alongside the exact main database file they were written
# against.
#
# Shipping them was a corruption route in both directions. A backup tars
# ``anthias.db`` and ``anthias.db-wal`` at two different instants while
# the fleet keeps writing, so the pair in the archive need not be
# consistent; and ``recover()`` extracts over a live config dir, so an
# archive that carries no ``-wal`` (its source device was on the
# rollback journal) leaves *this* device's old ``-wal`` next to a
# brand-new ``anthias.db`` — SQLite then replays one database's log into
# another and the first read says ``database disk image is malformed``
# (Sentry ANTHIAS-67/68, raised out of the post-restore migrate).
#
# So the archive carries the main database alone, as a consistent
# snapshot taken through SQLite itself (see ``_snapshot_databases``), and
# a restore clears the sidecars of each database it restores.
_DB_SIDECAR_SUFFIXES = backup_paths.DB_SIDECAR_SUFFIXES

_CONFIG_FILES = backup_paths.CONFIG_FILES
_CONFIG_SUBTREES = backup_paths.CONFIG_SUBTREES


class _MemberChecks(Protocol):
    """The name checks ``backup_paths`` and ``anthias_native`` share."""

    def is_runtime_member(self, name: str, /) -> bool: ...

    def is_safe_member_name(self, name: str, /) -> bool: ...

    def is_db_file(self, name: str, /) -> bool: ...

    def is_db_sidecar(self, name: str, /) -> bool: ...

    def is_asset_member(self, name: str, /) -> bool: ...


class _NativeRestore(Protocol):
    """``anthias_native.backup``'s restore: see ``_recover_natively``."""

    @property
    def ArchiveError(self) -> type[Exception]: ...

    def scan(
        self,
        archive: str,
        wanted: dict[str, int],
        present: list[str],
        /,
    ) -> tuple[list[str], dict[str, bytes | None]]: ...

    def extract(
        self,
        archive: str,
        home: str,
        /,
        *,
        skip: list[str],
        disk_reserve: int,
        on_skip: Callable[[str, str, str], None],
        on_database: Callable[[str, bytes, bytes], bool],
    ) -> dict[str, int]: ...


def _load_member_checks() -> _MemberChecks:
    """The Rust member checks, unless ``ANTHIAS_NATIVE_DISABLE`` says no."""
    if native.enabled('backup'):
        from anthias_native import backup as native_backup

        return native_backup
    logger.info('Backup member checks: using the Python implementation')
    return backup_paths


def _load_native_restore() -> _NativeRestore | None:
    """The Rust restore extraction, unless ``ANTHIAS_NATIVE_DISABLE`` says
    no; ``None`` means ``recover()`` extracts with ``tarfile``."""
    if native.enabled('backup'):
        from anthias_native import backup as native_backup

        return native_backup
    return None


_member_checks = _load_member_checks()
_native_restore = _load_native_restore()


# Busy-wait budget for the pre-backup snapshot. In WAL mode the snapshot
# is an ordinary reader and never waits; on the rollback journal it only
# has to outlast a writer mid-transaction. Past that the archive falls
# back to the file as it sits on disk.
_SNAPSHOT_TIMEOUT_S = 10.0

# How long a restore waits for the live database's write lock before it
# gives up. Restoring goes through SQLite (see
# ``_restore_database_online``), so it only has to outlast a writer
# mid-transaction; the viewer has been told to stop by then.
_RESTORE_TIMEOUT_S = 30.0


def _db_paths(home: str) -> list[str]:
    """Every database file a backup or restore has to reason about."""
    return [
        path.join(home, config_dir, db_file)
        for config_dir in _CONFIG_DIRS
        for db_file in _DB_FILES
    ]


def _is_db_file(name: str) -> bool:
    """True for a tar member that is a database directly under a config dir."""
    return _member_checks.is_db_file(name)


def _is_db_sidecar(name: str) -> bool:
    """True for a ``-wal`` / ``-shm`` / ``-journal`` tar member.

    See ``backup_paths.is_db_sidecar``.
    """
    return _member_checks.is_db_sidecar(name)


class BackupSnapshotError(Exception):
    """A database could not be captured whole for a backup archive."""


def _has_wal_tail(db_path: str) -> bool:
    """True if ``db_path`` is a WAL-mode database with a non-empty log.

    Bytes 18 and 19 of the SQLite header are the read/write format
    versions, both 2 in WAL mode. A non-empty ``-wal`` beside such a
    file may hold commits that have not been checkpointed into it yet.
    """
    try:
        with open(db_path, 'rb') as f:
            header = f.read(20)
        return (
            header[:16] == b'SQLite format 3\x00'
            and header[18:20] == b'\x02\x02'
            and path.getsize(db_path + '-wal') > 0
        )
    except OSError:
        return False


def _snapshot_databases(home: str, dest_dir: str) -> dict[str, str]:
    """Copy each backed-up database into ``dest_dir`` through SQLite.

    Returns ``{arcname: snapshot_path}`` for the archive to ship in
    place of the live file. Taring ``anthias.db`` directly is not a
    snapshot: the server and Celery keep writing while the archive is
    built, and a checkpoint (or, on the rollback journal, any commit)
    can rewrite pages of the main file while ``tar`` is half way through
    reading it. The online-backup API copies the database under a single
    read transaction, so the copy is one point-in-time state, WAL tail
    included, and nothing has to be checkpointed first.

    Best effort by design: a database that cannot be snapshotted (held
    locked past the timeout, not actually SQLite) is left out of the
    result and the archive ships the file as it is on disk, which is
    what a backup always did — strictly better than failing the
    operator's download. Except in WAL mode with a non-empty ``-wal``:
    the archive never carries sidecars, so the main file alone would be
    missing every commit still in the log, and that fails the backup
    with ``BackupSnapshotError`` instead of passing for a good one.
    """
    snapshots: dict[str, str] = {}
    for db_path in _db_paths(home):
        arcname = path.relpath(db_path, home).replace(os.sep, '/')
        if arcname.split('/', 1)[0] not in directories:
            continue  # not part of the archive at all
        if path.islink(db_path):
            # An upgraded device keeps ``.anthias/screenly.db`` as a
            # back-compat symlink to ``anthias.db``
            # (bin/migrate_legacy_paths.sh). Snapshotting it would ship
            # a second, independent copy of the same database under the
            # legacy name, and a restore would land that copy as a
            # regular file which then diverges from the real one. Leave
            # it to ``tar``, which records it as the symlink it is; the
            # file it points at is snapshotted under its own name.
            continue
        if not path.isfile(db_path):
            continue
        snapshot = path.join(dest_dir, arcname.replace('/', '_'))
        try:
            src = sqlite3.connect(
                db_path, timeout=_SNAPSHOT_TIMEOUT_S, isolation_level=None
            )
            try:
                # Take the read lock *before* backup(), so it is bounded.
                # ``Connection.backup()`` retries SQLITE_BUSY / LOCKED
                # in a sleep loop with no limit, so against a writer
                # holding the rollback journal's exclusive lock it would
                # block create_backup() (and the streamed download)
                # forever, whatever ``timeout`` says. An explicit read
                # transaction acquires the shared lock through the busy
                # handler instead, raising "database is locked" once
                # the timeout runs out; holding it, backup() never has
                # to wait for the source again.
                src.execute('BEGIN')
                src.execute('SELECT count(*) FROM sqlite_master').fetchone()
                dst = sqlite3.connect(snapshot)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
        except sqlite3.Error as exc:
            if _has_wal_tail(db_path):
                raise BackupSnapshotError(
                    f'Could not snapshot {db_path} for backup, and its '
                    'write-ahead log holds commits the file on disk does '
                    'not; refusing to ship an archive without them'
                ) from exc
            logger.warning(
                'Could not snapshot %s for backup; shipping the file as '
                'it is on disk',
                db_path,
                exc_info=True,
            )
            continue
        snapshots[arcname] = snapshot
    return snapshots


def _add_runtime_tree(tar: tarfile.TarFile, home: str) -> None:
    """Add the runtime directories to ``tar``, databases as snapshots."""
    with tempfile.TemporaryDirectory(prefix='anthias-backup-') as tmp:
        snapshots = _snapshot_databases(home, tmp)

        def member_filter(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
            # The live database file is replaced by its snapshot below.
            if member.name in snapshots:
                return None
            return _exclude_from_backup(member)

        for directory in directories:
            tar.add(
                path.join(home, directory),
                arcname=directory,
                filter=member_filter,
            )
        for arcname, snapshot in sorted(snapshots.items()):
            tar.add(snapshot, arcname=arcname)


def _clear_db_sidecars(db_paths: set[str]) -> None:
    """Delete the SQLite sidecars a restore has just orphaned.

    ``recover()`` overwrites the main database file in place. Any
    ``-wal`` / ``-shm`` left beside it belongs to the database that was
    there a moment ago, and SQLite would replay it into the restored one
    on the next open. Removing them is what makes the restored file the
    whole truth.

    Only ``db_paths``, the databases the archive actually replaced, are
    touched: a live database the archive did not carry keeps its WAL,
    which may hold its only copy of committed rows. And a sidecar that
    cannot be removed is not just logged and stepped over: the restored
    database is then known to be one open away from the corruption this
    exists to prevent, so the ``OSError`` fails the restore.
    """
    for db_path in sorted(db_paths):
        for suffix in _DB_SIDECAR_SUFFIXES:
            try:
                remove(db_path + suffix)
            except FileNotFoundError:
                continue


def _is_runtime_member(name: str) -> bool:
    """True if a tar member is part of the Anthias runtime.

    See ``backup_paths.is_runtime_member`` for the whitelist.
    """
    return _member_checks.is_runtime_member(name)


def _exclude_from_backup(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    """Filter applied to every member as a backup archive is built.

    Ships only runtime state (see ``_is_runtime_member``); everything
    else under the backed-up directories is dropped. Within the
    whitelisted media store it also drops half-finished uploads:
    ``tar.add`` recurses, and the asset dir holds several kinds of
    in-progress file, each of which can be gigabytes of something nobody
    finished sending — ``.uploads/<id>.part`` from the browser,
    ``<upload_id>.tmp`` from the REST API, and ``.import-<hex>`` (plus
    its ``.part``) from the content importer, which allows 5 GiB. All are
    meaningless once restored, so they only inflate the archive.
    """
    if not _is_runtime_member(member.name):
        return None

    parts = member.name.split('/')
    if parts[0] in _ASSET_DIRS and len(parts) > 1:
        if STAGED_UPLOAD_DIR in parts:
            return None
        leaf = parts[-1]
        if leaf.endswith(('.tmp', '.part')) or leaf.startswith('.import-'):
            return None
    return member


default_archive_name = 'anthias-backup'
static_dir = 'anthias/staticfiles'


def _safe_tar_member(member: tarfile.TarInfo, dest_root: str) -> bool:
    """Validate a TarInfo for safe extraction under dest_root.

    Reject:
      - absolute paths (drive-letter or starts-with-/)
      - any '..' path component (parent traversal)
      - anything that is not runtime state (see ``_is_runtime_member``);
        this whitelist is what keeps keys, logs and stray files out
      - links and special files (symlinks, hardlinks, devices, FIFOs)
      - members that resolve outside dest_root after normalisation
      - a file where a directory is on disk, or the other way round
        (writing it would fail the whole restore half way through)

    Returning False from here causes the extractor to skip the member
    rather than raise — partial recovery is preferable to bailing out
    on the first weird entry, but the calling code logs a warning so
    silent skips are visible.

    This is the Python restore. ``anthias_native.backup.extract`` applies
    the same rules for the Rust one.
    """
    name = member.name
    # Name-only checks: absolute paths, '..' or empty components, and
    # the runtime whitelist (see ``backup_paths.is_safe_member_name``).
    # The whitelist is what keeps a crafted backup from planting a key
    # or dropping a stray file on the device.
    if not _member_checks.is_safe_member_name(name):
        return False
    # The whitelist reads a backslash as a separator, so such a name
    # passed it as if it were nested; on disk it is one file at the top
    # of dest_root, outside the runtime directories.
    if '\\' in name:
        return False
    if member.issparse() or not (member.isfile() or member.isdir()):
        return False
    # Final defence: resolve the destination path and confirm it stays
    # under dest_root. Catches any normalisation gap above.
    target = path.realpath(path.join(dest_root, name))
    root = path.realpath(dest_root)
    if not (target == root or target.startswith(root + os.sep)):
        return False
    return not _conflicts_on_disk(member, target)


def _conflicts_on_disk(member: tarfile.TarInfo, target: str) -> bool:
    """True if what is on disk at ``target`` (a resolved path) cannot
    take ``member``: a file over a directory, a directory over a file, or
    a file below something that is not a directory."""
    if member.isdir():
        return path.lexists(target) and not path.isdir(target)
    if path.isdir(target):
        return True
    parent = path.dirname(target)
    while not path.lexists(parent):
        parent = path.dirname(parent)
    return not path.isdir(parent)


# Free space a restored media file leaves at its destination. One that
# would eat into it is skipped: a backup holds the whole media library,
# and a restore that fills the SD card takes the database and every
# other writer on the device down with it. A file is staged beside the
# one it replaces, so it needs its whole size free even when it
# overwrites a copy of itself. The settings and the database are not
# held to the reserve, only to fitting: they are small, and a restore
# without them is no restore.
_RESTORE_DISK_RESERVE_BYTES = 64 * 1024 * 1024


def _fits_on_disk(member: tarfile.TarInfo, target: str) -> bool:
    """True if ``member`` can be written at ``target`` (see
    ``_RESTORE_DISK_RESERVE_BYTES``)."""
    reserve = (
        _RESTORE_DISK_RESERVE_BYTES if _is_asset_member(member.name) else 0
    )
    directory = path.dirname(target)
    while not path.isdir(directory):
        directory = path.dirname(directory)
    stat = os.statvfs(directory)
    return member.size + reserve <= stat.f_bavail * stat.f_frsize


class BackupRecoverError(Exception):
    """Raised when a backup archive cannot be safely recovered."""


class DeviceKeysError(BackupRecoverError):
    """The device keys in a backup could not be opened (wrong password)."""


class IncompatibleBackupError(BackupRecoverError):
    """Raised when a backup was made by a newer, incompatible version.

    A subclass of ``BackupRecoverError`` so existing ``except`` clauses
    still treat it as a failed restore, but distinct so the recover
    views can surface its specific "upgrade first" message instead of
    the generic "invalid archive" one.
    """


# Metadata member carried at the archive root. It records which version
# of Anthias produced the archive so a restore can refuse a backup from
# a newer release (whose data this system may not understand) and can
# tell that an older backup needs its database migrated up. Kept at the
# root, outside the two runtime directories, so it is never written to
# disk on restore — it is read for the version check and then ignored by
# the extraction whitelist.
BACKUP_MANIFEST_NAME = 'anthias-backup.json'

# The manifest is a few hundred bytes of JSON. A bigger one is not ours,
# and is refused rather than read into memory.
_MAX_MANIFEST_BYTES = 64 * 1024

# Bump only if the archive layout itself changes shape in a way an older
# reader could not parse. It is independent of the schema version below.
BACKUP_FORMAT_VERSION = 1

# The Django app whose migrations define the backup's data schema. The
# schema version is the highest migration number applied for this app —
# monotonic across releases and readable from disk without a database.
_SCHEMA_APP_LABEL = 'anthias_app'


def _current_schema_version() -> int | None:
    """Highest ``anthias_app`` migration number this code carries.

    Read from the migration files on disk (no database connection), so
    it is available both when writing a backup and when validating one.
    Returns ``None`` if the migration graph can't be read; callers treat
    an unknown version as "can't decide", so a lookup failure never
    stamps a wrong number into a backup nor wrongly rejects a restore.
    """
    try:
        from django.db.migrations.loader import MigrationLoader

        loader = MigrationLoader(None, ignore_no_migrations=True)
        numbers = [
            int(prefix)
            for (app_label, name) in loader.disk_migrations
            if app_label == _SCHEMA_APP_LABEL
            and (prefix := name.split('_', 1)[0]).isdigit()
        ]
        return max(numbers, default=0)
    except Exception:
        logger.exception('Could not determine the backup schema version')
        return None


def _build_manifest(device_keys: bool = False) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        'format': BACKUP_FORMAT_VERSION,
        'anthias_version': get_anthias_release(),
        'schema_version': _current_schema_version(),
        'created_at': datetime.now(UTC).isoformat(),
    }
    if device_keys:
        manifest['device_keys'] = True
    return manifest


def _add_bytes(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mtime = int(datetime.now(UTC).timestamp())
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(payload))


def _add_manifest(
    tar: tarfile.TarFile, device_keys: bytes | None = None
) -> None:
    """Write the version manifest (and the opt-in, encrypted device
    keys, see ``lib.identity_backup``) into an archive as it is built."""
    from anthias_server.lib import identity_backup

    manifest = _build_manifest(device_keys is not None)
    _add_bytes(
        tar,
        BACKUP_MANIFEST_NAME,
        json.dumps(manifest, indent=2).encode('utf-8'),
    )
    if device_keys is not None:
        _add_bytes(tar, identity_backup.MEMBER, device_keys)


def _read_manifest(tar: tarfile.TarFile) -> dict[str, Any] | None:
    """Return the parsed manifest, or None for a pre-versioning backup."""
    try:
        member = tar.getmember(BACKUP_MANIFEST_NAME)
    except KeyError:
        return None
    fobj = (
        tar.extractfile(member)
        if member.isfile() and member.size <= _MAX_MANIFEST_BYTES
        else None
    )
    if fobj is None:
        raise BackupRecoverError('The backup manifest is unreadable.')
    return _parse_manifest(fobj.read())


def _parse_manifest(payload: bytes) -> dict[str, Any] | None:
    """The manifest's JSON object; None if it is not one, which is then
    treated like a pre-versioning backup."""
    try:
        data = json.loads(payload.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _check_backup_compatibility(manifest: dict[str, Any] | None) -> None:
    """Reject a backup this system is too old to restore.

    A backup whose schema is newer than this code's may carry data an
    older Anthias cannot represent, so restoring it would silently
    corrupt state — refuse it and tell the operator to upgrade first.
    An older or equal backup is accepted; its database is migrated up
    afterwards (see ``_upgrade_restored_database``). A pre-versioning
    backup (no manifest) predates every schema we know, so it is treated
    as older and accepted.
    """
    if not manifest:
        return
    backup_schema = manifest.get('schema_version')
    # bool is an int subclass; a boolean here is a malformed manifest,
    # not a schema number.
    if isinstance(backup_schema, bool) or not isinstance(backup_schema, int):
        return
    current = _current_schema_version()
    if current is None:
        # Couldn't read our own schema — don't guess, don't block.
        logger.warning(
            'Skipping backup version check: local schema version unknown'
        )
        return
    if backup_schema > current:
        release = manifest.get('anthias_version') or 'a newer release'
        raise IncompatibleBackupError(
            f'This backup was created by a newer version of Anthias '
            f'({release}, data schema {backup_schema}) than this system '
            f'supports (data schema {current}). Upgrade Anthias to at '
            f'least that version before restoring this backup.'
        )


def _upgrade_restored_database() -> None:
    """Bring a just-restored database up to the current schema.

    An older backup's database is behind this code's migrations; run
    them so the restore is immediately consistent. The startup ``migrate``
    pass is the backstop if this fails, so a failure is logged rather
    than aborting the restore. Skipped under the test environment, where
    there is no real database to migrate.
    """
    if getenv('ENVIRONMENT') == 'test':
        return
    try:
        from django.core.management import call_command
        from django.db import connections

        # recover() rewrote the database file under this worker's cached
        # SQLite connection, which still points at the old file. Drop it
        # so migrate (and everything after) opens a fresh handle on the
        # restored database rather than migrating a stale one.
        connections.close_all()
        # ``fake_initial`` for the same reason bin/start_server.sh passes
        # ``--fake-initial``: a backup from before Django managed the
        # schema already has ``assets`` but no migration records, so a
        # plain migrate stops at "table assets already exists" and the
        # restored database is left without every later table until the
        # next restart.
        call_command(
            'migrate', interactive=False, verbosity=0, fake_initial=True
        )
    except Exception:
        logger.exception(
            'Post-restore database migration failed; the next startup '
            'migrate will retry'
        )


def _forget_restored_credentials() -> None:
    """Revoke every API token and drop every controller pairing that
    came in with a restored database.

    A backup is a copy of the database, token hashes included. Without
    this, restoring device A's backup onto device B would make A's
    tokens (and A's controller) valid on B, and a restore could plant a
    token that survives revoking the one used to upload it. Tokens are
    cheap to issue again; the operator re-creates the ones they need
    and re-joins the controller.
    """
    try:
        from django.db import connections
        from django.utils import timezone

        from anthias_server.app.models import ApiToken, ManagementController
        from anthias_server.lib import management

        connections.close_all()
        controllers = list(
            ManagementController.objects.select_related('token')
        )
        ApiToken.objects.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
        if controllers or management.management_enabled():
            management._revoke_and_forget(controllers)
        logger.info('Revoked the API tokens carried by the restored backup')
    except Exception:
        logger.exception('Revoking restored API tokens failed')


def _live_device_id() -> str | None:
    """This device's telemetry id before a restore, or ``None`` when it
    has none or it can't be read (then nothing is put back)."""
    try:
        from anthias_server.app.models import DeviceIdentity

        row = DeviceIdentity.objects.filter(
            pk=DeviceIdentity.SINGLETON_PK
        ).first()
    except Exception:
        logger.exception('Reading the device id before restore failed')
        return None
    return row.device_id if row is not None else None


def _put_back_device_id(device_id: str | None) -> None:
    """Make sure the restored, migrated database holds this device's id.

    ``_keep_live_device_identity`` already did that in the staged copy,
    except for a backup from before the ``device_identity`` table: that
    one has no table to write to, the restore drops this device's row
    with the rest of the schema, and the migration recreates the table
    empty. Telemetry can't send the backup's id in between (it has
    none), only fail on the missing table.
    """
    if device_id is None:
        return
    try:
        from django.db import connections

        from anthias_server.app.models import DeviceIdentity

        connections.close_all()
        DeviceIdentity.objects.update_or_create(
            pk=DeviceIdentity.SINGLETON_PK,
            defaults={'device_id': device_id},
        )
    except Exception:
        logger.exception('Putting the device id back after restore failed')


# gzip level for backup archives. The bulk of a backup is video/image
# assets that are already compressed, so the default level 9 burns
# minutes of single-core CPU on an SBC for ~no size win — measured
# 98 s for 355 MB on a Pi 4 (~3.6 MB/s); a multi-GB library on a Pi 3
# runs well past the browser's request timeout (issue #2987, the
# "Get backup never downloads" report). Level 1 is ~4-5x faster and
# within a couple of percent on size for this content mix.
BACKUP_COMPRESSLEVEL = 1

# Chunk size for stream_backup(). 64 KiB matches the pipe capacity on
# Linux so the tar producer thread and the HTTP writer interleave
# without either side stalling on tiny reads.
_STREAM_CHUNK_BYTES = 64 * 1024


def backup_archive_name(name: str = default_archive_name) -> str:
    return '{}-{}.tar.gz'.format(
        name if name else default_archive_name,
        datetime.now(UTC).strftime('%Y-%m-%dT%H-%M-%S'),
    )


def stream_backup(device_keys: bytes | None = None) -> Generator[bytes]:
    """Yield a backup tar.gz as it is being built.

    The download path used to write the whole archive to disk before
    sending the first byte. tar+gzip of a multi-GB asset library takes
    minutes on an SBC, and a browser kills a request that has produced
    no response bytes for ~5 minutes — so "Get backup" simply never
    completed on devices with a real content library (issue #2987).
    Streaming starts the response immediately, keeps bytes flowing for
    the whole build, and as a bonus never needs staging space on the
    (often nearly full) SD card.

    A producer thread feeds ``tarfile`` through a pipe; the generator
    reads the other end. A consumer that disconnects mid-download
    closes the read end, the producer hits ``BrokenPipeError`` and
    stops — no orphaned thread keeps taring. A producer failure
    (missing directory, unreadable file) is re-raised here once the
    stream drains, so the response aborts mid-transfer instead of
    completing 200 with a silently truncated archive.
    """
    home = getenv('HOME') or ''
    read_fd, write_fd = os.pipe()
    produce_error: list[BaseException] = []

    def produce() -> None:
        try:
            with (
                os.fdopen(write_fd, 'wb') as write_file,
                tarfile.open(
                    fileobj=write_file,
                    mode='w|gz',
                    compresslevel=BACKUP_COMPRESSLEVEL,
                ) as tar,
            ):
                _add_manifest(tar, device_keys)
                _add_runtime_tree(tar, home)
        except BrokenPipeError:
            logger.info('backup download cancelled by the client')
        except Exception as exc:
            logger.exception('backup stream failed')
            produce_error.append(exc)

    producer = threading.Thread(
        target=produce, name='backup-stream', daemon=True
    )
    producer.start()
    drained = False
    try:
        with os.fdopen(read_fd, 'rb') as read_file:
            while chunk := read_file.read(_STREAM_CHUNK_BYTES):
                yield chunk
        drained = True
    finally:
        producer.join(timeout=5)
        # Only surface producer failures on the drained path: a
        # GeneratorExit (client went away) shouldn't morph into a
        # spurious error.
        if drained and produce_error:
            raise produce_error[0]


async def astream_backup(
    device_keys: bytes | None = None,
) -> AsyncGenerator[bytes]:
    """Async front-end to stream_backup() for the ASGI download view.

    StreamingHttpResponse only *streams* an asynchronous iterator under
    ASGI. Handed a synchronous generator, Django's __aiter__ falls back
    to ``await sync_to_async(list)(...)``, which drains the generator
    whole — i.e. builds the entire archive (and buffers every chunk in
    a RAM list) before the first response byte goes out. That silently
    reintroduces the exact 0-bytes-then-timeout failure stream_backup()
    was written to fix, and risks OOM on a 1 GB Pi with a multi-GB
    library (issue #3073). Driving the sync generator one chunk at a
    time off the event loop keeps bytes flowing as the tar is built and
    the footprint flat.

    A single-worker executor serialises every touch of the sync
    generator — both ``next()`` and the cleanup ``close()`` — onto one
    thread. They therefore can never overlap: if the client disconnects
    mid-``next()``, the queued ``close()`` runs only after that
    ``next()`` returns, so we avoid ``ValueError: generator already
    executing`` and the leaked producer thread that a cross-thread
    close would cause. A dedicated executor (rather than Django's
    shared sync pool) also keeps the long blocking pipe read from
    wedging unrelated sync work.
    """
    loop = asyncio.get_running_loop()
    gen = stream_backup(device_keys)
    executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix='backup-stream-reader'
    )

    def next_chunk() -> bytes | None:
        # next(gen, None) rather than bare next() so exhaustion returns
        # a sentinel instead of raising StopIteration, which can't
        # cross the executor boundary cleanly. stream_backup() only ever
        # yields non-empty bytes, so None is an unambiguous end marker.
        return next(gen, None)

    try:
        while True:
            chunk = await loop.run_in_executor(executor, next_chunk)
            if chunk is None:
                break
            yield chunk
    finally:
        # On client disconnect Django aclose()s this generator. Closing
        # the sync generator throws GeneratorExit into stream_backup at
        # its yield, so its own finally joins the producer thread and
        # closes the pipe (the producer's next write then hits
        # BrokenPipeError and exits) — nothing is left taring.
        try:
            await loop.run_in_executor(executor, gen.close)
        finally:
            executor.shutdown(wait=False)


# How long an archive written by create_backup() (the REST API path)
# stays downloadable. The API returns its name for an immediate fetch;
# leaving archives around indefinitely kept a copy of the secret key
# and the password hash on disk for anyone who could guess the name.
BACKUP_ARCHIVE_TTL_S = 60 * 60


def archive_expired(file_path: str, now: float | None = None) -> bool:
    try:
        mtime = path.getmtime(file_path)
    except OSError:
        return False
    return (now if now is not None else time.time()) - mtime > (
        BACKUP_ARCHIVE_TTL_S
    )


def prune_archives(directory: str, now: float | None = None) -> int:
    """Delete expired backup archives in ``directory``. Never raises."""
    removed = 0
    try:
        names = listdir(directory)
    except OSError:
        return 0
    for entry in names:
        if not entry.endswith('.tar.gz'):
            continue
        full = path.join(directory, entry)
        if path.isfile(full) and archive_expired(full, now):
            try:
                remove(full)
                removed += 1
            except OSError:
                logger.warning('Could not remove expired backup %s', full)
    return removed


def create_backup(name: str = default_archive_name) -> str:
    home = getenv('HOME') or ''
    archive_name = backup_archive_name(name)
    file_path = path.join(home, static_dir, archive_name)

    if not path.exists(path.join(home, static_dir)):
        makedirs(path.join(home, static_dir), exist_ok=True)
    prune_archives(path.join(home, static_dir))

    if path.isfile(file_path):
        remove(file_path)

    try:
        with tarfile.open(
            file_path, 'w:gz', compresslevel=BACKUP_COMPRESSLEVEL
        ) as tar:
            _add_manifest(tar)
            _add_runtime_tree(tar, home)
    except (OSError, BackupSnapshotError):
        remove(file_path)
        raise

    return archive_name


def _is_asset_member(name: str) -> bool:
    """True for a tar member that lives inside the media store."""
    return _member_checks.is_asset_member(name)


class _RestoreTimeout(Exception):
    """The live database stayed locked past ``_RESTORE_TIMEOUT_S``."""


def _restore_database_online(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    home: str,
    extract_kwargs: dict[str, Any],
) -> bool:
    """Copy an archived database into the live one through SQLite.

    Returns False, having written nothing, when there is no live
    database to restore into (or the file there is not one); the caller
    then extracts the member as a plain file, which is safe because no
    connection can be open on a database that does not exist.

    Writing the archived file over the live one is not safe while it
    is open. The server keeps one SQLite connection per worker thread,
    and Celery and the viewer keep their own, each with the old
    ``-shm`` mapped. Overwriting the main file and deleting its
    sidecars under them leaves those handles on a write-ahead-log index
    that no longer exists: the next write on the restored database
    makes a new one, and every other connection then fails with
    ``disk I/O error`` until it happens to be dropped. On a device that
    meant the web interface answering 500 for up to half a minute after
    a restore that had reported success.

    The online-backup API instead writes the archived pages into the
    live database as one ordinary write transaction, through its own
    WAL. Every open connection sees the restored contents on its next
    read and nothing has to be deleted, so the old log can never be
    replayed into the new file either. The database also stays in the
    journal mode it was in, whatever mode the archived copy used.
    """
    target = path.realpath(path.join(home, member.name))
    root = path.realpath(home)
    if not target.startswith(root + os.sep):
        raise BackupRecoverError(
            f'Refusing to restore {member.name!r} outside {home!r}.'
        )
    if _live_database(root, target) is None:
        return False

    # Stage the archived copy beside the live file, under a name no
    # database lookup will ever open, and read it from there.
    directory = path.dirname(member.name)
    staged_name = f'{directory}/.restore-{uuid.uuid4().hex}.tmp'
    staged_path = path.realpath(path.join(root, staged_name))
    if not staged_path.startswith(root + os.sep):
        raise BackupRecoverError(
            f'Refusing to restore {member.name!r} outside {home!r}.'
        )
    try:
        tar.extract(
            member.replace(name=staged_name, deep=False), **extract_kwargs
        )
        _copy_into_live_database(
            staged_path,
            target,
            member.name,
            verify=_pin_restore_files(root, staged_path, target, member.name),
        )
    finally:
        for suffix in ('', *_DB_SIDECAR_SUFFIXES):
            try:
                remove(staged_path + suffix)
            except FileNotFoundError:
                pass
    return True


def _copy_into_live_database(
    staged_path: str,
    target: str,
    name: str,
    verify: Callable[..., None] | None = None,
) -> None:
    """Copy the archived database at ``staged_path`` into the live one at
    ``target`` through SQLite's online-backup API.

    See ``_restore_database_online`` for why. Raises
    ``BackupRecoverError``, with ``target`` untouched, if the staged file
    is not a database or the live one stays locked.

    ``verify`` runs once SQLite has opened the live database (before
    the staged copy is rewritten to its page size), again once both are
    open and before a page is copied; raising there leaves ``target``
    untouched too. It runs a last time with ``copied=True`` after the
    copy, where raising can only fail the restore. See
    ``_pin_restore_files``.
    """
    if not _is_sqlite_database(staged_path):
        raise BackupRecoverError(f'{name!r} in the backup is not a database.')
    try:
        _copy_staged_pages(staged_path, target, verify)
    finally:
        # Matching the page size opens the staged copy read-write, which
        # can leave a -journal / -wal / -shm beside it. The staged file
        # itself belongs to the caller (or the extension) to remove.
        for suffix in _DB_SIDECAR_SUFFIXES:
            try:
                remove(staged_path + suffix)
            except FileNotFoundError:
                pass


def _copy_staged_pages(
    staged_path: str, target: str, verify: Callable[..., None] | None
) -> None:
    """The SQLite part of ``_copy_into_live_database``."""
    try:
        dst = sqlite3.connect(target, timeout=_RESTORE_TIMEOUT_S)
        try:
            if verify is not None:
                # Before the page-size rewrite opens the staged copy by
                # name too.
                verify()
            _match_live_page_size(staged_path, dst)
            _keep_live_device_identity(staged_path, dst)
            # immutable=1: a read with no locking and no sidecars, so a
            # staged copy in WAL mode does not grow a -wal / -shm of its
            # own.
            src = sqlite3.connect(
                f'file:{urllib.parse.quote(staged_path)}?immutable=1',
                uri=True,
            )
            try:
                if verify is not None:
                    verify()
                deadline = time.monotonic() + _RESTORE_TIMEOUT_S

                def give_up_when_late(
                    status: int, remaining: int, total: int
                ) -> None:
                    # ``Connection.backup()`` retries SQLITE_BUSY with no
                    # limit; raising here is the only way to bound it,
                    # and the destination is left untouched when it does.
                    if time.monotonic() > deadline:
                        raise _RestoreTimeout(target)

                src.backup(dst, progress=give_up_when_late)
                if verify is not None:
                    # A swap that happened during the copy cannot be
                    # undone, but the restore must not report success.
                    verify(copied=True)
            finally:
                src.close()
        finally:
            dst.close()
    except _RestoreTimeout:
        raise BackupRecoverError(
            f'The database stayed locked for {_RESTORE_TIMEOUT_S:.0f}s; '
            'nothing was restored into it.'
        ) from None


_SQLITE_HEADER = b'SQLite format 3\x00'
_BENEATH_DIR_FLAGS = (
    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
)


def _open_parent_beneath(root: str, file_path: str) -> int | None:
    """A handle on the directory holding ``file_path``, reached from
    ``root`` one component at a time without following a link (as
    ``anthias_native.backup`` walks it). None if the path leaves
    ``root`` or a component on the way is a link, not a directory, or
    gone.
    """
    relative = path.relpath(path.dirname(file_path), root)
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return None
    fd = os.open(root, _BENEATH_DIR_FLAGS)
    if relative == os.curdir:
        return fd
    for part in relative.split(os.sep):
        try:
            child = os.open(part, _BENEATH_DIR_FLAGS, dir_fd=fd)
        except OSError:
            # ELOOP (a link), ENOTDIR, ENOENT: not the directory that
            # was checked.
            return None
        finally:
            os.close(fd)
        fd = child
    return fd


def _regular_file_beneath(
    root: str, file_path: str, *, database: bool = False
) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the regular file at ``file_path``, found
    without following a link anywhere below ``root``; None if there is
    none (or, with ``database``, if it does not start with the SQLite 3
    header).
    """
    parent = _open_parent_beneath(root, file_path)
    if parent is None:
        return None
    try:
        leaf = path.basename(file_path)
        try:
            fd = os.open(
                leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent
            )
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            if database and os.read(fd, 16) != _SQLITE_HEADER:
                return None
            return st.st_dev, st.st_ino
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _live_database(root: str, target: str) -> tuple[int, int] | None:
    """The identity of the live database at ``target``, if there is one
    there (see ``_regular_file_beneath``)."""
    return _regular_file_beneath(root, target, database=True)


def _pin_restore_files(
    root: str, staged_path: str, target: str, name: str
) -> Callable[..., None]:
    """Record which files ``staged_path`` and ``target`` are now, and
    return a check that they still are.

    SQLite can only be given a path: it opens it by name, and resolves
    links (``/proc/self/fd`` ones included) to a path of its own first,
    so it cannot be handed the directory ``anthias_native.backup``
    verified. The check is therefore made on both sides of the open:
    the identities here, taken through a no-follow walk from ``root``,
    and the same walk again once SQLite holds both files open
    (``_copy_into_live_database`` runs it before the first page is
    written, and again after the last one, before the restore counts as
    done). A component swapped for a link, or a file swapped for
    another, that is still in place at either check is refused.

    This narrows the window rather than closing it. Nothing here can
    see the descriptor SQLite opened, so a swap made before the open
    and undone before the check still gets through, and SQLite opens
    the ``-wal`` / ``-shm`` by name later still. Racing it takes write
    access to ``HOME``, which already lets the files be written
    directly.
    """
    pinned = (
        _regular_file_beneath(root, staged_path),
        _live_database(root, target),
    )
    if None in pinned:
        raise BackupRecoverError(
            f'The destination of {name!r} changed while it was restored.'
        )

    def verify(copied: bool = False) -> None:
        now = (
            _regular_file_beneath(root, staged_path),
            _live_database(root, target),
        )
        if now != pinned:
            outcome = (
                'the restore cannot vouch for where it was copied'
                if copied
                else 'nothing was restored into it'
            )
            raise BackupRecoverError(
                f'The destination of {name!r} changed while it was '
                f'restored; {outcome}.'
            )

    return verify


def _match_live_page_size(staged_path: str, dst: sqlite3.Connection) -> None:
    """Rewrite the staged database at the page size of ``dst``.

    SQLite cannot back up into a WAL database whose page size differs
    from the source's; it refuses with "attempt to write a readonly
    database". Archives of databases created by older SQLite releases
    (1 KiB pages) hit that. Every path that copies a staged archive into
    the live database must call this, with ``dst`` open, before opening
    the immutable source connection.
    """
    live_page_size = int(dst.execute('PRAGMA page_size').fetchone()[0])
    if _sqlite_page_size(staged_path) != live_page_size:
        _rewrite_page_size(staged_path, live_page_size)


_DEVICE_IDENTITY_TABLE = 'device_identity'


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _keep_live_device_identity(
    staged_path: str, dst: sqlite3.Connection
) -> None:
    """Give the staged database this device's telemetry id.

    The id identifies the device, not its content, so restoring screen
    A's backup onto screen B must leave B reporting as B. The staged
    copy is rewritten before a page is copied, so the live database
    never holds A's id, not even for a moment: Celery's telemetry task
    reads it from another process and could send it.

    When the live database has no id, the staged copy's is dropped too,
    and the device carries its legacy Redis id over or makes a new one
    (``telemetry.get_device_id``). When the live id can't be read, the
    staged copy is left as it is: most restores are a device's own
    backup, and guessing "none" would mint a new id for it.
    """
    try:
        live_rows = (
            dst.execute(
                'SELECT id, device_id, created_at FROM device_identity'
            ).fetchall()
            if _has_table(dst, _DEVICE_IDENTITY_TABLE)
            else []
        )
    except sqlite3.Error:
        logger.exception('Could not read the device id before restoring')
        return
    _set_device_identity(staged_path, live_rows)


def _drop_device_identity(db_path: str) -> None:
    """Drop the backup's telemetry id from a database restored where
    there was none. With no database of its own this device has no id
    to keep, and keeping the backup's would report it as the device the
    backup came from (see ``_keep_live_device_identity``). Best effort:
    it must not fail a restore that placed the file."""
    try:
        _set_device_identity(db_path, [])
    except sqlite3.Error:
        logger.exception('Could not drop the restored device id')


def _set_device_identity(db_path: str, rows: list[tuple[object, ...]]) -> None:
    """Replace the ``device_identity`` rows in the database file at
    ``db_path``, one no connection is open on. Older backups have no
    such table and are left alone: ``_put_back_device_id`` handles them
    once the restored database has been migrated."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        if not _has_table(conn, _DEVICE_IDENTITY_TABLE):
            return
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM device_identity')
        conn.executemany(
            'INSERT INTO device_identity (id, device_id, created_at) '
            'VALUES (?, ?, ?)',
            rows,
        )
        conn.execute('COMMIT')
        # Fold a WAL write back into the file, keeping its journal mode:
        # the staged copy is read through an immutable connection, which
        # ignores a -wal, and a placed file has its sidecars cleared.
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        conn.close()


def _sqlite_page_size(file_path: str) -> int:
    """The page size recorded in a SQLite file's header."""
    with open(file_path, 'rb') as f:
        f.seek(16)
        raw = int.from_bytes(f.read(2), 'big')
    # The header stores 65536 as 1, since it does not fit in two bytes.
    return 65536 if raw == 1 else raw


# SQLite cannot bind a PRAGMA argument, so each valid page size maps to a
# fixed statement rather than formatting one from the live database's value.
_PAGE_SIZE_PRAGMAS = {
    512: 'PRAGMA page_size=512',
    1024: 'PRAGMA page_size=1024',
    2048: 'PRAGMA page_size=2048',
    4096: 'PRAGMA page_size=4096',
    8192: 'PRAGMA page_size=8192',
    16384: 'PRAGMA page_size=16384',
    32768: 'PRAGMA page_size=32768',
    65536: 'PRAGMA page_size=65536',
}


def _rewrite_page_size(file_path: str, page_size: int) -> None:
    """Rebuild the private staged database at ``page_size``.

    VACUUM cannot change the page size of a WAL database, so the staged
    copy is moved to the rollback journal first. It is only ever read
    once more, through an immutable connection, and is then deleted.
    """
    pragma = _PAGE_SIZE_PRAGMAS.get(page_size)
    if pragma is None:
        raise BackupRecoverError(
            f'The live database reports an invalid page size ({page_size}).'
        )
    conn = sqlite3.connect(file_path, isolation_level=None)
    try:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute(pragma)
        conn.execute('VACUUM')
    finally:
        conn.close()
    if _sqlite_page_size(file_path) != page_size:
        raise BackupRecoverError(
            'Could not convert the database in the backup to the page '
            f'size of the live one ({page_size} bytes).'
        )


def _is_sqlite_database(file_path: str) -> bool:
    """True if ``file_path`` starts with the SQLite 3 header."""
    try:
        with open(file_path, 'rb') as f:
            return f.read(16) == _SQLITE_HEADER
    except OSError:
        return False


def _extract_asset_atomically(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    home: str,
    extract_kwargs: dict[str, Any],
) -> None:
    """Extract one media-store file via a sibling temp name + ``os.replace``.

    ``tar.extract`` writes straight to the member's final path, so an
    asset that already exists on the device is truncated and then
    refilled in place — while the viewer may be fetching that exact
    file over ``/anthias_assets/<name>``. Django's ``FileResponse``
    declares ``Content-Length`` from the file as it is at the moment
    the response is built and then streams the same open fd to EOF, so
    a restore that lands a *larger* copy makes the body overrun the
    header (uvicorn: "Response content longer than Content-Length",
    Sentry ANTHIAS-37) and a *smaller* one makes it fall short
    ("Response content shorter than Content-Length"). Either way the
    viewer has already been handed a spliced half-old/half-new image.

    Staging to a sibling and renaming makes the swap a single inode
    change: an in-flight response keeps reading the inode it opened and
    still matches the length it promised, and no request can ever
    observe a half-written asset. This is the same contract every other
    writer of the media store already keeps (``processing.py``,
    ``celery_tasks.py``, ``views.py``, ``integrations/ingest.py``) —
    restore was the one path that did not.

    The staging name is dot-prefixed *and* ``.tmp``-suffixed so both of
    ``views_files.anthias_assets``' transient-file guards refuse to
    serve it, ``_exclude_from_backup`` keeps it out of the next
    archive, and the hourly ``cleanup()`` sweep collects it if the
    process dies between the extract and the rename.
    """
    directory = path.dirname(member.name)
    staged_name = f'{directory}/.restore-{uuid.uuid4().hex}.tmp'
    staged = member.replace(name=staged_name, deep=False)
    # The caller already ran _safe_tar_member, but both paths below are
    # built from archive entry names and handed to os.replace/remove, so
    # confirm they stay under home right where they are used.
    root = path.realpath(home)
    staged_path = path.realpath(path.join(root, staged_name))
    final_path = path.realpath(path.join(root, member.name))
    if not (
        staged_path.startswith(root + os.sep)
        and final_path.startswith(root + os.sep)
    ):
        raise BackupRecoverError(
            f'Refusing to restore {member.name!r} outside {home!r}.'
        )
    try:
        tar.extract(staged, **extract_kwargs)
        os.replace(staged_path, final_path)
    except BaseException:
        try:
            remove(staged_path)
        except OSError:
            pass
        raise


class KeysRestore(StrEnum):
    """What happened to the device keys a backup may carry."""

    NONE = 'none'  # the backup has none
    RESTORED = 'restored'
    SKIPPED = 'skipped'  # present, but no password was given


def _read_device_keys(
    tar: tarfile.TarFile, password: str | None
) -> tuple[KeysRestore, dict[str, bytes]]:
    """Open the device keys before anything is written.

    A wrong password raises (BackupRecoverError), so a restore never
    goes half way and then fails on the keys.
    """
    from anthias_server.lib import identity_backup

    try:
        member = tar.getmember(identity_backup.MEMBER)
    except KeyError:
        return KeysRestore.NONE, {}
    if not password:
        return KeysRestore.SKIPPED, {}
    fobj = tar.extractfile(member) if member.isfile() else None
    if fobj is None or member.size > identity_backup.MAX_BUNDLE_BYTES:
        return _open_device_keys(None, password)
    return _open_device_keys(fobj.read(), password)


def _open_device_keys(
    bundle: bytes | None, password: str
) -> tuple[KeysRestore, dict[str, bytes]]:
    """Decrypt the device keys a backup carries; ``bundle`` is None when
    the member is there but is not a readable file."""
    from anthias_server.lib import identity_backup

    if bundle is None:
        raise DeviceKeysError(
            _('The device keys in this backup are unreadable.')
        )
    try:
        files = identity_backup.unpack(bundle, password)
    except identity_backup.IdentityBackupError as exc:
        raise DeviceKeysError(str(exc)) from exc
    return KeysRestore.RESTORED, files


def _check_layout(names: Collection[str]) -> None:
    """Refuse an archive that is not an Anthias backup at all."""
    new_present = all(d in names for d in directories)
    legacy_present = all(d in names for d in legacy_directories)
    if not new_present and not legacy_present:
        raise BackupRecoverError('Archive is wrong.')


def _log_skipped(name: str, reason: str, detail: str = '') -> None:
    if reason == 'sidecar':
        # Archives written before the sidecars were dropped still carry
        # them. They are not unsafe in the path-traversal sense, just
        # never writable — see _DB_SIDECAR_SUFFIXES.
        logger.info(
            'Skipping SQLite sidecar carried by an older archive: %r', name
        )
    elif reason == 'too-large':
        logger.warning(
            'Skipping tar member too large to restore: %r (%s)', name, detail
        )
    else:
        logger.warning(
            'Skipping unsafe tar member during recover: %r%s',
            name,
            f' ({detail})' if detail else '',
        )


@dataclass
class _RestoreResult:
    """What a restore pass leaves for the steps after it."""

    keys_state: KeysRestore = KeysRestore.NONE
    key_files: dict[str, bytes] = field(default_factory=dict)
    restored_any_db: bool = False


def recover(file_path: str, keys_password: str | None = None) -> KeysRestore:
    """Restore a backup. ``keys_password`` opens its device keys.

    The archive is read and written by ``anthias_native.backup`` (Rust)
    unless ``ANTHIAS_NATIVE_DISABLE`` switches it off, and by ``tarfile``
    otherwise. Both refuse the same members, but only the native path
    writes through directory handles it walked without following links;
    the ``tarfile`` fallback is less hardened (see
    ``_recover_with_tarfile``). The steps after it (database migration,
    credential reset, device keys) are the same either way.
    """
    from anthias_server.lib import identity_backup

    home = getenv('HOME')
    if not home:
        logger.error('No HOME variable')
        # Alternatively, we can raise an Exception using a custom message,
        # or we can create a new class that extends Exception.
        sys.exit(1)

    device_id = _live_device_id()
    if _native_restore is not None:
        result = _recover_natively(
            _native_restore, file_path, home, keys_password
        )
    else:
        result = _recover_with_tarfile(file_path, home, keys_password)

    # The archive may hold an older schema; migrate the restored
    # database up to what this system expects.
    _upgrade_restored_database()
    if result.restored_any_db:
        _forget_restored_credentials()
        _put_back_device_id(device_id)

    if result.key_files:
        identity_backup.install(result.key_files)

    remove(file_path)
    return result.keys_state


def _recover_natively(
    native_restore: _NativeRestore,
    file_path: str,
    home: str,
    keys_password: str | None,
) -> _RestoreResult:
    """Restore with ``anthias_native.backup``.

    ``scan`` reads the whole archive first without writing: a truncated
    or corrupt archive is refused here, before anything on the device
    changes, and it hands back the manifest and device keys for the
    checks below. ``extract`` then streams it again and writes. Every
    database member comes back through ``on_database`` to be copied into
    the live database through SQLite (see ``_restore_database_online``).
    """
    from anthias_server.lib import identity_backup

    result = _RestoreResult()
    try:
        names, found = native_restore.scan(
            file_path,
            {
                BACKUP_MANIFEST_NAME: _MAX_MANIFEST_BYTES,
                identity_backup.MEMBER: identity_backup.MAX_BUNDLE_BYTES,
            },
            [*directories, *legacy_directories],
        )
    except native_restore.ArchiveError as exc:
        raise BackupRecoverError(str(exc)) from exc
    _check_layout(set(names))

    manifest = None
    if BACKUP_MANIFEST_NAME in found:
        payload = found[BACKUP_MANIFEST_NAME]
        if payload is None:
            raise BackupRecoverError('The backup manifest is unreadable.')
        manifest = _parse_manifest(payload)
    # Version guard: refuse a backup from a newer release before we
    # write anything.
    _check_backup_compatibility(manifest)
    if identity_backup.MEMBER in found:
        if keys_password:
            result.keys_state, result.key_files = _open_device_keys(
                found[identity_backup.MEMBER], keys_password
            )
        else:
            result.keys_state = KeysRestore.SKIPPED

    renamed_dbs: list[tuple[str, str, tuple[int, int]]] = []
    root = path.realpath(home)

    def on_database(name: str, staged: bytes, target: bytes) -> bool:
        result.restored_any_db = True
        staged_path, target_path = os.fsdecode(staged), os.fsdecode(target)
        # Both paths are handed back by name, so look at them the way
        # the extension did: no link followed below ``root``. And check
        # again once SQLite has them open (see _pin_restore_files).
        if _live_database(root, target_path) is not None:
            _copy_into_live_database(
                staged_path,
                target_path,
                name,
                verify=_pin_restore_files(
                    root, staged_path, target_path, name
                ),
            )
            return True
        # No live database there: the extension renames the staged file
        # into place as-is once this returns. That rename can still fail
        # (something appears at ``target`` first), and then the sidecars
        # beside ``target`` are not ours to delete. Remember which file
        # was staged; the cleanup below only touches a target that turned
        # into it (a rename keeps the inode).
        _drop_device_identity(staged_path)
        staged_id = _regular_file_beneath(root, staged_path)
        if staged_id is None:
            raise BackupRecoverError(
                f'The destination of {name!r} changed while it was restored.'
            )
        renamed_dbs.append((name, target_path, staged_id))
        return False

    def installed_dbs() -> set[str]:
        # ``target`` is where the file lands after any back-compat
        # symlink (``.screenly`` -> ``.anthias``), so clear the sidecars
        # of both names. See _clear_db_sidecars.
        installed: set[str] = set()
        for name, target_path, staged_id in renamed_dbs:
            if _regular_file_beneath(root, target_path) == staged_id:
                installed.add(path.join(home, name))
                installed.add(target_path)
        return installed

    try:
        stats = native_restore.extract(
            file_path,
            home,
            skip=[BACKUP_MANIFEST_NAME, identity_backup.MEMBER],
            disk_reserve=_RESTORE_DISK_RESERVE_BYTES,
            on_skip=_log_skipped,
            on_database=on_database,
        )
    except native_restore.ArchiveError as exc:
        raise BackupRecoverError(str(exc)) from exc
    finally:
        _clear_db_sidecars(installed_dbs())
    logger.info(
        'Restored %d files (%d bytes) and %d directories; skipped %d',
        stats['files'],
        stats['bytes'],
        stats['directories'],
        stats['skipped'],
    )
    return result


def _recover_with_tarfile(
    file_path: str, home: str, keys_password: str | None
) -> _RestoreResult:
    """Restore with ``tarfile``: the ``ANTHIAS_NATIVE_DISABLE`` fallback.

    This is the restore as it was before the native extension, kept for
    when that has to be switched off. It is not equivalent to it: each
    member is checked by resolved path (``_safe_tar_member``) and then
    written by path, so a directory under ``HOME`` swapped for a link
    between the check and the write is followed. Winning that race
    needs write access to ``HOME``, which already allows writing the
    files directly, but the native path closes it and this one does not.
    """
    logger.warning(
        'Restoring with the tarfile fallback (ANTHIAS_NATIVE_DISABLE); '
        'its writes are not pinned against a concurrent link swap.'
    )
    try:
        return _extract_with_tarfile(file_path, home, keys_password)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        # A cut-off or corrupt gzip stream surfaces from ``gzip``, not as
        # a ``tarfile.TarError``. It is an invalid upload all the same.
        raise BackupRecoverError(f'The archive is unreadable: {exc}') from exc


def _check_tar_end(tar: tarfile.TarFile) -> None:
    """Hold the ``tarfile`` pass to the rules the native reader applies.

    ``tarfile`` ends the member list at the first header it cannot read
    (a short block, a bad checksum) as if it were the end of the
    archive, so a truncated upload would restore its leading members.
    The archive must instead end exactly between members or with a zero
    block. After that, the compressed stream is read to EOF so ``gzip``
    checks its trailer (``BadGzipFile``, or ``EOFError`` for a cut-off
    stream), and at most ``_TRAILING_DATA_LIMIT`` bytes may follow: a
    small upload must not make the restore inflate a gzip bomb.
    """
    stream = tar.fileobj
    if stream is None:
        return
    # ``tarfile`` stopped after reading the block at ``tar.offset``, so
    # the stream already sits past it. Seeking back on a ``GzipFile``
    # rewinds to byte 0 and inflates the whole archive again; take the
    # block from the reader instead when it still has it.
    start, block = getattr(stream, 'last_read', (-1, b''))
    if start != tar.offset:
        stream.seek(tar.offset)
        block = stream.read(tarfile.BLOCKSIZE)
    if block and (len(block) < tarfile.BLOCKSIZE or block.strip(b'\0')):
        raise BackupRecoverError(
            'The archive is truncated or damaged after its last readable '
            'member.'
        )
    trailing = 0
    while chunk := stream.read(_TRAILING_READ_CHUNK):
        trailing += len(chunk)
        if trailing > _TRAILING_DATA_LIMIT:
            raise BackupRecoverError(
                'The archive has too much data after its end.'
            )


class _GzipBlockReader(gzip.GzipFile):
    """``GzipFile`` that keeps the data of its last ``read`` and its offset.

    ``_check_tar_end`` needs the header block ``tarfile`` stopped at,
    which ``tarfile`` has already read; this lets it reuse that block
    rather than seek backwards, which re-inflates the archive from the
    start.
    """

    last_read: tuple[int, bytes] = (-1, b'')

    def read(self, size: int | None = -1) -> bytes:
        start = self.tell()
        data = super().read(size)
        self.last_read = (start, data)
        return data


# Same bound as ``DRAIN_LIMIT`` in ``rust/anthias_native/src/restore.rs``.
_TRAILING_DATA_LIMIT = 1024 * 1024
_TRAILING_READ_CHUNK = 64 * 1024


def _extract_with_tarfile(
    file_path: str, home: str, keys_password: str | None
) -> _RestoreResult:
    from anthias_server.lib import identity_backup

    result = _RestoreResult()
    with (
        _GzipBlockReader(file_path) as stream,
        tarfile.open(fileobj=stream, mode='r:') as tar,
    ):
        _check_layout(tar.getnames())
        _check_tar_end(tar)

        # Version guard: refuse a backup from a newer release before we
        # write anything. Raises IncompatibleBackupError, which the
        # recover views surface with its "upgrade first" message.
        _check_backup_compatibility(_read_manifest(tar))
        result.keys_state, result.key_files = _read_device_keys(
            tar, keys_password
        )

        # Manually iterate so each member is validated before any
        # filesystem write. Avoids tarfile.extractall's older
        # path-traversal vulnerabilities (Zip Slip / CVE-2007-4559).
        # If running on Python with PEP-706 extraction filters
        # (3.11.4+/3.12+), pass `filter='data'` for belt-and-suspenders
        # protection; older interpreters fall back to our own
        # validation only.
        extract_kwargs: dict[str, Any] = {'path': home}
        if hasattr(tarfile, 'data_filter'):
            extract_kwargs['filter'] = 'data'
        restored_dbs: set[str] = set()
        try:
            for member in tar.getmembers():
                # The manifest and the device keys were read above; they
                # are not runtime state and never go to disk as-is.
                if member.name in (
                    BACKUP_MANIFEST_NAME,
                    identity_backup.MEMBER,
                ):
                    continue
                if _is_db_sidecar(member.name):
                    _log_skipped(member.name, 'sidecar')
                    continue
                if not _safe_tar_member(member, home):
                    _log_skipped(member.name, 'unsafe')
                    continue
                target = path.realpath(path.join(home, member.name))
                if member.isfile() and not _fits_on_disk(member, target):
                    _log_skipped(
                        member.name, 'too-large', f'{member.size} bytes'
                    )
                    continue
                if member.isfile() and _is_db_file(member.name):
                    db_path = path.join(home, member.name)
                    result.restored_any_db = True
                    # A live database is restored into through SQLite,
                    # so the connections the server, Celery and the
                    # viewer hold on it stay valid. See
                    # _restore_database_online.
                    if _restore_database_online(
                        tar, member, home, extract_kwargs
                    ):
                        continue
                    tar.extract(member, **extract_kwargs)
                    _drop_device_identity(path.realpath(db_path))
                    # No live database was there, so the file was written
                    # as-is. On an upgraded device ``.screenly`` and
                    # ``screenly.db`` are back-compat symlinks to
                    # ``.anthias/anthias.db`` (bin/migrate_legacy_paths.sh),
                    # so a pre-rebrand archive's database is extracted
                    # through them into the canonical file. SQLite keeps the
                    # WAL beside the file it resolves to, so clear the
                    # sidecars of both the name as written and the file it
                    # landed in.
                    restored_dbs.add(db_path)
                    restored_dbs.add(path.realpath(db_path))
                elif member.isfile() and _is_asset_member(member.name):
                    # Swapped in atomically — a live request for this
                    # asset must never see it half-written. See
                    # _extract_asset_atomically.
                    _extract_asset_atomically(
                        tar, member, home, extract_kwargs
                    )
                else:
                    tar.extract(member, **extract_kwargs)
        finally:
            # The main database file has just been replaced; anything
            # left of the old one's write-ahead log would be replayed
            # into it on the next open. Clear the sidecars before that
            # open happens, also when a later member failed to extract
            # and the restore is about to fail half done.
            _clear_db_sidecars(restored_dbs)
    return result

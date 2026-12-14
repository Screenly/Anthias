import asyncio
import gzip
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from os import path
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from anthias_native import backup as native_backup
from django.http import StreamingHttpResponse

from anthias_common.utils import STAGED_UPLOAD_DIR
from anthias_server.lib import backup_helper, backup_paths
from anthias_server.lib.backup_helper import (
    BACKUP_MANIFEST_NAME,
    BackupRecoverError,
    BackupSnapshotError,
    IncompatibleBackupError,
    _current_schema_version,
    _is_db_file,
    _is_db_sidecar,
    astream_backup,
    backup_archive_name,
    create_backup,
    recover,
    static_dir,
    stream_backup,
)


@pytest.fixture(params=['rust', 'python'])
def member_checks(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Run every test here against both implementations.

    The Rust version (``anthias_native.backup``: the member checks and
    the restore extraction) is the default; the Python one
    (``backup_paths`` and ``tarfile``) is the ``ANTHIAS_NATIVE_DISABLE``
    fallback. Both have to pass the whole suite.
    """
    rust = request.param == 'rust'
    monkeypatch.setattr(
        backup_helper,
        '_member_checks',
        native_backup if rust else backup_paths,
    )
    monkeypatch.setattr(
        backup_helper, '_native_restore', native_backup if rust else None
    )
    return str(request.param)


pytestmark = pytest.mark.usefixtures('member_checks')


@pytest.fixture
def backup_home() -> Iterator[str]:
    """Exercises create_backup() / recover() under a temporary $HOME so a
    developer running the test on a real workstation never has their
    ~/anthias checkout or ~/.anthias config wiped by tearDown's
    rmtree."""
    tmp_home = tempfile.mkdtemp(prefix='anthias-backup-test-')
    # Populate the layout create_backup() expects to tar up so the
    # call has something to read.
    os.makedirs(path.join(tmp_home, '.anthias'))
    os.makedirs(path.join(tmp_home, 'anthias_assets'))

    home_patch = mock.patch.dict(os.environ, {'HOME': tmp_home})
    home_patch.start()

    assert not path.isdir(path.join(tmp_home, static_dir))

    try:
        yield tmp_home
    finally:
        home_patch.stop()
        shutil.rmtree(tmp_home, ignore_errors=True)


def test_get_backup_name(backup_home: str) -> None:
    dt = datetime(2016, 7, 19, 12, 42, 12, tzinfo=UTC)
    expected_archive_name = 'anthias-backup-2016-07-19T12-42-12.tar.gz'
    with mock.patch(
        'anthias_server.lib.backup_helper.datetime'
    ) as mock_datetime:
        mock_datetime.now.return_value = dt
        archive_name = create_backup()
        assert archive_name == expected_archive_name


def test_recover(backup_home: str) -> None:
    archive_name = create_backup()
    file_path = path.join(backup_home, static_dir, archive_name)
    assert path.isfile(file_path)
    recover(file_path)
    assert not path.isfile(file_path)


@pytest.mark.django_db
def test_recover_revokes_restored_tokens_and_pairings(
    backup_home: str,
) -> None:
    from django.contrib.auth.models import User

    from anthias_server.app.models import ApiToken, ManagementController
    from anthias_server.lib import api_tokens, management

    user = User.objects.create_user(
        username='op', password='pw-for-tests'
    )  # NOSONAR
    with mock.patch.object(api_tokens, 'tokens_enabled', return_value=True):
        token, _ = api_tokens.create_token(user, 'script')
        ctoken, _ = api_tokens.create_token(user, 'Controller: Lobby')
    ManagementController.objects.create(
        name='Lobby', url='https://c:8443', fingerprint='c' * 64, token=ctoken
    )
    with (
        mock.patch.object(management, 'apply_caddy', return_value=True),
        mock.patch.object(management, '_set_management_enabled'),
    ):
        backup_helper._forget_restored_credentials()
    assert not ApiToken.objects.filter(revoked_at__isnull=True).exists()
    assert not ManagementController.objects.exists()
    token.refresh_from_db()
    assert token.revoked_at is not None


def test_recover_forgets_credentials_only_when_a_database_came_back(
    backup_home: str,
) -> None:
    archive_name = create_backup()
    file_path = path.join(backup_home, static_dir, archive_name)
    with mock.patch.object(
        backup_helper, '_forget_restored_credentials'
    ) as forget:
        recover(file_path)
    # The fixture home has no database, so nothing was restored.
    forget.assert_not_called()


def test_backup_archive_name_falls_back_on_empty_name() -> None:
    dt = datetime(2016, 7, 19, 12, 42, 12, tzinfo=UTC)
    with mock.patch(
        'anthias_server.lib.backup_helper.datetime'
    ) as mock_datetime:
        mock_datetime.now.return_value = dt
        assert (
            backup_archive_name('')
            == 'anthias-backup-2016-07-19T12-42-12.tar.gz'
        )
        assert (
            backup_archive_name('lobby') == 'lobby-2016-07-19T12-42-12.tar.gz'
        )


def test_stream_backup_round_trips_through_recover(
    backup_home: str,
) -> None:
    # The settings page download streams the archive as it is built
    # (issue #2987: the staged-file path produced no response bytes
    # for minutes and browsers gave up). The streamed bytes must be a
    # well-formed tar.gz that recover() accepts unchanged.
    marker = path.join(backup_home, '.anthias', 'anthias.conf')
    with open(marker, 'w') as f:
        f.write('[viewer]\n')

    chunks = list(stream_backup())
    assert chunks

    os.makedirs(path.join(backup_home, static_dir), exist_ok=True)
    file_path = path.join(backup_home, static_dir, 'streamed.tar.gz')
    with open(file_path, 'wb') as f:
        f.write(b''.join(chunks))

    with tarfile.open(file_path, 'r:gz') as tar:
        names = tar.getnames()
    assert '.anthias' in names
    assert 'anthias_assets' in names
    assert '.anthias/anthias.conf' in names

    os.remove(marker)
    recover(file_path)
    assert path.isfile(marker)


def test_stream_backup_stops_when_consumer_disconnects(
    backup_home: str,
) -> None:
    # A closed browser connection must not leave the producer thread
    # taring forever — the generator's pipe close propagates as
    # BrokenPipeError and the thread exits.
    stream = stream_backup()
    assert next(stream)
    stream.close()  # GeneratorExit → read end closed
    main_thread = threading.main_thread()
    for thread in threading.enumerate():
        if thread.name == 'backup-stream' and thread is not main_thread:
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_astream_backup_response_streams_under_asgi(
    backup_home: str,
) -> None:
    # Regression for issue #3073. StreamingHttpResponse only streams an
    # *asynchronous* iterator under ASGI; handed a sync generator,
    # Django's __aiter__ does `await sync_to_async(list)(...)` — it
    # builds the whole archive in RAM before the first byte, which
    # reproduced the original 0-bytes-then-timeout failure. The download
    # view must wrap the producer in astream_backup() so Django takes
    # its real streaming path (is_async == True) and round-trips back
    # through recover() unchanged.
    marker = path.join(backup_home, '.anthias', 'anthias.conf')
    with open(marker, 'w') as f:
        f.write('[viewer]\n')

    response = StreamingHttpResponse(
        astream_backup(), content_type='application/x-tgz'
    )
    # The crux of the fix: a sync generator would leave this False and
    # send Django down the list()-buffering branch.
    assert response.is_async is True

    async def drain() -> list[bytes]:
        # aiter(response) is exactly what Django's ASGI handler consumes.
        return [part async for part in aiter(response)]

    chunks = asyncio.run(drain())
    assert chunks

    os.makedirs(path.join(backup_home, static_dir), exist_ok=True)
    file_path = path.join(backup_home, static_dir, 'astreamed.tar.gz')
    with open(file_path, 'wb') as out_file:
        out_file.write(b''.join(chunks))

    with tarfile.open(file_path, 'r:gz') as tar:
        names = tar.getnames()
    assert '.anthias/anthias.conf' in names

    os.remove(marker)
    recover(file_path)
    assert path.isfile(marker)


def test_astream_backup_stops_producer_when_consumer_disconnects(
    backup_home: str,
) -> None:
    # A client that disconnects mid-download makes Django aclose() the
    # async generator. Cleanup must stop the producer thread (and not
    # raise) — a cross-thread close racing an in-flight next() would
    # leave it taring forever (PR #3074 review).
    marker = path.join(backup_home, '.anthias', 'anthias.conf')
    with open(marker, 'w') as f:
        f.write('[viewer]\n')

    async def take_one_then_disconnect() -> None:
        agen = astream_backup()
        first = await agen.__anext__()
        assert first
        await agen.aclose()  # GeneratorExit cleanup path

    asyncio.run(take_one_then_disconnect())

    main_thread = threading.main_thread()
    for thread in threading.enumerate():
        if thread.name == 'backup-stream' and thread is not main_thread:
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture
def legacy_home() -> Iterator[str]:
    """Backups produced by pre-rename releases used `.screenly` and
    `screenly_assets` as top-level archive entries. recover() must keep
    accepting them so users can still restore those backups."""
    tmp_home = tempfile.mkdtemp(prefix='anthias-backup-legacy-test-')
    try:
        yield tmp_home
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)


def _build_legacy_tarball(tmp_home: str) -> str:
    # Stage the legacy layout in a scratch dir, then tar it up with
    # top-level `.screenly/` and `screenly_assets/` arcnames.
    scratch = tempfile.mkdtemp(prefix='anthias-backup-stage-')
    try:
        os.makedirs(path.join(scratch, '.screenly'))
        os.makedirs(path.join(scratch, 'screenly_assets'))
        with open(path.join(scratch, '.screenly', 'screenly.conf'), 'w') as f:
            f.write('[main]\nconfigdir = .screenly\n')
        with open(path.join(scratch, 'screenly_assets', 'a.mp4'), 'wb') as f:
            f.write(b'video-stub')

        archive = path.join(tmp_home, 'legacy-backup.tar.gz')
        # Write mode: building a fixture tarball, not extracting it.
        # arcnames are hardcoded test inputs, so no path-traversal
        # surface. NOSONAR(python:S5042)
        with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
            tar.add(
                path.join(scratch, '.screenly'),
                arcname='.screenly',
            )
            tar.add(
                path.join(scratch, 'screenly_assets'),
                arcname='screenly_assets',
            )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return archive


def test_recover_accepts_legacy_archive(legacy_home: str) -> None:
    archive = _build_legacy_tarball(legacy_home)

    with mock.patch.dict(os.environ, {'HOME': legacy_home}):
        recover(archive)

    # Archive removed (recover() unlinks on success).
    assert not path.isfile(archive)
    # Legacy entries restored under the patched HOME.
    assert path.isfile(path.join(legacy_home, '.screenly', 'screenly.conf'))
    assert path.isfile(path.join(legacy_home, 'screenly_assets', 'a.mp4'))


def test_recover_rejects_unrelated_archive(legacy_home: str) -> None:
    archive = path.join(legacy_home, 'random.tar.gz')
    scratch = tempfile.mkdtemp(prefix='anthias-backup-bogus-')
    try:
        os.makedirs(path.join(scratch, 'unrelated'))
        # Write mode: building a fixture tarball, not extracting it.
        # NOSONAR(python:S5042)
        with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
            tar.add(
                path.join(scratch, 'unrelated'),
                arcname='unrelated',
            )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    with (
        mock.patch.dict(os.environ, {'HOME': legacy_home}),
        pytest.raises(BackupRecoverError),
    ):
        recover(archive)


def test_recover_skips_path_traversal_member(legacy_home: str) -> None:
    """A malicious tarball with a `..` member must not write outside
    $HOME. The required top-level entries are still present, so
    recover() proceeds, but the unsafe member should be skipped."""
    archive = path.join(legacy_home, 'malicious.tar.gz')
    scratch = tempfile.mkdtemp(prefix='anthias-backup-mal-')
    try:
        os.makedirs(path.join(scratch, '.anthias'))
        os.makedirs(path.join(scratch, 'anthias_assets'))
        with open(path.join(scratch, '.anthias', 'anthias.conf'), 'w') as f:
            f.write('[main]\n')
        payload = path.join(scratch, 'evil.txt')
        with open(payload, 'wb') as f:
            f.write(b'pwned')

        # NOSONAR(python:S5042) — fixture builder, write mode.
        with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
            tar.add(path.join(scratch, '.anthias'), arcname='.anthias')
            tar.add(
                path.join(scratch, 'anthias_assets'),
                arcname='anthias_assets',
            )
            # The hostile member: a relative escape attempt that
            # would land at $HOME/../evil.txt under naive extraction.
            tar.add(payload, arcname='../evil.txt')
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    with mock.patch.dict(os.environ, {'HOME': legacy_home}):
        recover(archive)

    # Legit member extracted; hostile one skipped.
    assert path.isfile(path.join(legacy_home, '.anthias', 'anthias.conf'))
    parent_of_home = path.dirname(legacy_home)
    assert not path.exists(path.join(parent_of_home, 'evil.txt'))


@pytest.mark.parametrize(
    'relative',
    [
        f'anthias_assets/{STAGED_UPLOAD_DIR}/abc.part',
        'anthias_assets/deadbeef.tmp',
        'anthias_assets/.import-deadbeef.mp4',
        'anthias_assets/.import-deadbeef.mp4.part',
    ],
)
def test_backup_excludes_half_finished_uploads(
    backup_home: str, relative: str
) -> None:
    """A backup taken mid-upload would otherwise carry gigabytes of a
    file nobody finished sending, and that is meaningless once
    restored — the session writing it is gone."""
    staged = path.join(backup_home, relative)
    os.makedirs(path.dirname(staged), exist_ok=True)
    with open(staged, 'wb') as f:
        f.write(b'0' * 1024)
    keep = path.join(backup_home, 'anthias_assets', 'deadbeef.mp4')
    with open(keep, 'wb') as f:
        f.write(b'1' * 16)

    archive = create_backup(name='exclusion-test')
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        names = tar.getnames()

    assert not [n for n in names if n.endswith(path.basename(staged))]
    assert [n for n in names if n.endswith('deadbeef.mp4')]


# Backup/restore work off a whitelist of runtime state (settings, the
# metadata DB, the default-asset manifest, db backups, and media
# assets). A backup ships only those; a restore writes only those.
# Everything else — SSH keys, SSL keys, logs, a Caddyfile, a file a
# crafted archive invents — is not runtime state and is refused, without
# enumerating specific dangerous names.

_OWNER_KEY = b'ssh-ed25519 AAAAOWNER owner@device\n'
_ATTACKER_KEY = b'ssh-ed25519 AAAAATTACKER attacker@evil\n'


def _stage_legit_layout(tar: tarfile.TarFile) -> None:
    """Add the two required top-level entries so recover() clears its
    "is this actually a backup?" check and goes on to process the
    member under test."""
    for directory in ('.anthias', 'anthias_assets'):
        info = tarfile.TarInfo(directory)
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        tar.addfile(info)
    body = b'[main]\n'
    conf = tarfile.TarInfo('.anthias/anthias.conf')
    conf.size = len(body)
    tar.addfile(conf, io.BytesIO(body))


def _add_file_member(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _seed_ssh_key(home: str) -> str:
    ssh_dir = path.join(home, '.ssh')
    os.makedirs(ssh_dir)
    keyfile = path.join(ssh_dir, 'authorized_keys')
    with open(keyfile, 'wb') as f:
        f.write(_OWNER_KEY)
    return keyfile


@pytest.mark.parametrize(
    'hostile_name',
    [
        '.ssh/authorized_keys',  # top-level dir, not runtime
        '../.ssh/authorized_keys',  # parent-of-HOME traversal
        '.anthias/../.ssh/authorized_keys',  # traversal via runtime prefix
    ],
)
def test_recover_cannot_plant_ssh_key(
    backup_home: str, hostile_name: str
) -> None:
    """A crafted restore upload must not land a key in
    ~/.ssh/authorized_keys. The member falls outside the runtime
    whitelist (and trips the traversal guard), so it is skipped and a
    pre-existing authorized_keys is left untouched."""
    keyfile = _seed_ssh_key(backup_home)

    archive = path.join(backup_home, 'malicious.tar.gz')
    # NOSONAR(python:S5042) — fixture builder, write mode.
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, hostile_name, _ATTACKER_KEY)

    recover(archive)  # backup_home already patches $HOME

    # Runtime member restored (recover() ran); attacker key never written.
    assert path.isfile(path.join(backup_home, '.anthias', 'anthias.conf'))
    with open(keyfile, 'rb') as f:
        assert f.read() == _OWNER_KEY


def test_recover_blocks_absolute_path_member(backup_home: str) -> None:
    """An absolute-path member aimed straight at ~/.ssh/authorized_keys
    is rejected before any write."""
    keyfile = _seed_ssh_key(backup_home)

    archive = path.join(backup_home, 'absolute.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, keyfile, _ATTACKER_KEY)  # arcname is absolute

    recover(archive)

    with open(keyfile, 'rb') as f:
        assert f.read() == _OWNER_KEY


def test_recover_blocks_symlink_escape(backup_home: str) -> None:
    """The classic tar symlink escape: a symlink member pointing out of
    the extraction root, then a file that writes *through* it.
    _safe_tar_member() rejects link members outright, so the symlink is
    never created and the real key is untouched."""
    keyfile = _seed_ssh_key(backup_home)

    archive = path.join(backup_home, 'symlink.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        link = tarfile.TarInfo('.anthias/sshlink')
        link.type = tarfile.SYMTYPE
        link.linkname = '../.ssh'
        tar.addfile(link)
        _add_file_member(
            tar, '.anthias/sshlink/authorized_keys', _ATTACKER_KEY
        )

    recover(archive)

    assert not path.islink(path.join(backup_home, '.anthias', 'sshlink'))
    with open(keyfile, 'rb') as f:
        assert f.read() == _OWNER_KEY


def test_recover_writes_only_runtime_files(backup_home: str) -> None:
    """Restore extracts the runtime whitelist (settings, DB, db backups,
    assets) and skips everything else under the config dir — a stray
    key, an SSL key, a shell script — even though it sits below an
    allowed top-level directory."""
    archive = path.join(backup_home, 'mixed.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        # Runtime members that must be restored.
        _add_file_member(tar, '.anthias/anthias.db', b'DBDATA')
        _add_file_member(tar, '.anthias/backups/dump.sqlite3', b'DUMP')
        _add_file_member(tar, 'anthias_assets/pic.jpg', b'JPEG')
        # Non-runtime members that must be skipped.
        _add_file_member(tar, '.anthias/authorized_keys', _ATTACKER_KEY)
        _add_file_member(tar, '.anthias/ssl/key.pem', b'PRIVKEY')
        _add_file_member(tar, '.anthias/evil.sh', b'#!/bin/sh\n')

    recover(archive)

    a = path.join(backup_home, '.anthias')
    assert path.isfile(path.join(a, 'anthias.conf'))
    assert path.isfile(path.join(a, 'anthias.db'))
    assert path.isfile(path.join(a, 'backups', 'dump.sqlite3'))
    assert path.isfile(path.join(backup_home, 'anthias_assets', 'pic.jpg'))
    assert not path.exists(path.join(a, 'authorized_keys'))
    assert not path.exists(path.join(a, 'ssl'))
    assert not path.exists(path.join(a, 'evil.sh'))


def test_recover_swaps_assets_atomically(backup_home: str) -> None:
    """A restore must not rewrite an asset in place.

    The viewer fetches assets over ``/anthias_assets/<name>`` while a
    restore is running, and Django's ``FileResponse`` declares
    ``Content-Length`` from the file as it stands when the response is
    built, then streams that same open fd to EOF. Truncating and
    refilling the path under a live reader therefore both corrupts what
    the viewer renders and breaks the promised length — overrunning it
    when the restored copy is larger (uvicorn: "Response content longer
    than Content-Length", Sentry ANTHIAS-37) and falling short when it
    is smaller. Staging to a sibling and renaming makes the swap one
    inode change, so an in-flight response is unaffected.
    """
    asset_dir = path.join(backup_home, 'anthias_assets')
    target = path.join(asset_dir, 'pic.jpg')
    old_bytes = b'OLD'
    new_bytes = b'NEW' * 100  # deliberately larger than what it replaces
    with open(target, 'wb') as f:
        f.write(old_bytes)
    old_inode = os.stat(target).st_ino

    archive = path.join(backup_home, 'assets.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/pic.jpg', new_bytes)

    # Stands in for the response that is already streaming this asset.
    with open(target, 'rb') as inflight:
        recover(archive)
        assert inflight.read() == old_bytes
        assert os.fstat(inflight.fileno()).st_size == len(old_bytes)

    assert os.stat(target).st_ino != old_inode
    with open(target, 'rb') as f:
        assert f.read() == new_bytes
    # The staging name is gone — no debris for the cleanup() sweep.
    assert os.listdir(asset_dir) == ['pic.jpg']


def test_extract_asset_refuses_path_outside_home(backup_home: str) -> None:
    """_extract_asset_atomically re-checks containment itself rather than
    trusting its caller, so an entry that escapes home never reaches
    os.replace even if _safe_tar_member were bypassed."""
    archive = path.join(backup_home, 'escape.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _add_file_member(tar, 'anthias_assets/../../escape.jpg', b'X')

    with tarfile.open(archive, 'r:gz') as tar:
        member = tar.getmembers()[0]
        with pytest.raises(BackupRecoverError):
            backup_helper._extract_asset_atomically(
                tar, member, backup_home, {'path': backup_home}
            )

    assert not path.exists(path.join(path.dirname(backup_home), 'escape.jpg'))


# Hostile archives. Each of these runs against both restore
# implementations (see the ``member_checks`` fixture).


def _listing(home: str) -> list[str]:
    """Every path under ``home``, relative, for 'nothing else changed'."""
    found = []
    for root, dirs, files in os.walk(home):
        for name in dirs + files:
            found.append(path.relpath(path.join(root, name), home))
    return sorted(found)


@pytest.mark.parametrize(
    ('member_type', 'linkname'),
    [
        (tarfile.SYMTYPE, '/etc/passwd'),
        (tarfile.SYMTYPE, '../.ssh/authorized_keys'),
        (tarfile.LNKTYPE, '.ssh/authorized_keys'),
        (tarfile.LNKTYPE, '../.ssh/authorized_keys'),
        (tarfile.CHRTYPE, ''),
        (tarfile.BLKTYPE, ''),
        (tarfile.FIFOTYPE, ''),
    ],
)
def test_recover_skips_links_devices_and_fifos(
    backup_home: str, member_type: bytes, linkname: str
) -> None:
    """Link and special-file members are never created, and a file
    member of the same name written after one lands as a plain file, not
    through it."""
    keyfile = _seed_ssh_key(backup_home)
    archive = path.join(backup_home, 'special.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        info = tarfile.TarInfo('anthias_assets/special')
        info.type = member_type
        info.linkname = linkname
        info.devmajor, info.devminor = 1, 3
        tar.addfile(info)
        _add_file_member(tar, 'anthias_assets/special', _ATTACKER_KEY)

    recover(archive)

    target = path.join(backup_home, 'anthias_assets', 'special')
    assert path.isfile(target) and not path.islink(target)
    assert os.stat(target).st_nlink == 1
    with open(keyfile, 'rb') as f:
        assert f.read() == _OWNER_KEY


def test_recover_does_not_follow_a_link_on_disk_out_of_home(
    backup_home: str, tmp_path: Path
) -> None:
    """A symlink already on the device that leads out of $HOME is not a
    way out: members below it are skipped, not written where it points."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    os.symlink(outside, path.join(backup_home, 'anthias_assets', 'out'))
    os.symlink(
        outside / 'missing', path.join(backup_home, 'anthias_assets', 'gone')
    )
    archive = path.join(backup_home, 'via-link.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/out/planted', b'X')
        _add_file_member(tar, 'anthias_assets/gone', b'X')
        _add_file_member(tar, 'anthias_assets/kept.png', b'PNG')

    recover(archive)

    assert list(outside.iterdir()) == []
    with open(path.join(backup_home, 'anthias_assets', 'kept.png'), 'rb') as f:
        assert f.read() == b'PNG'


def test_recover_keeps_the_last_of_duplicate_members(backup_home: str) -> None:
    """A name that occurs twice ends up with the last copy, as with
    ``tar``, and leaves no staging file behind."""
    archive = path.join(backup_home, 'dupes.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/pic.jpg', b'first')
        _add_file_member(tar, 'anthias_assets/pic.jpg', b'second')
        _add_file_member(tar, '.anthias/anthias.conf', b'[second]\n')

    recover(archive)

    asset_dir = path.join(backup_home, 'anthias_assets')
    assert os.listdir(asset_dir) == ['pic.jpg']
    with open(path.join(asset_dir, 'pic.jpg'), 'rb') as f:
        assert f.read() == b'second'
    with open(path.join(backup_home, '.anthias', 'anthias.conf'), 'rb') as f:
        assert f.read() == b'[second]\n'


def test_recover_skips_members_that_clash_with_the_disk(
    backup_home: str,
) -> None:
    """A file where a directory is (or the other way round) is skipped
    rather than failing the restore half way, and so is a duplicate that
    changes a member's type."""
    asset_dir = path.join(backup_home, 'anthias_assets')
    os.makedirs(path.join(asset_dir, 'is-a-dir'))
    with open(path.join(asset_dir, 'is-a-file'), 'wb') as f:
        f.write(b'keep')
    archive = path.join(backup_home, 'clash.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/is-a-dir', b'X')
        info = tarfile.TarInfo('anthias_assets/is-a-file')
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
        _add_file_member(tar, 'anthias_assets/is-a-file/below', b'X')
        _add_file_member(tar, 'anthias_assets/flip', b'file first')
        flip = tarfile.TarInfo('anthias_assets/flip')
        flip.type = tarfile.DIRTYPE
        tar.addfile(flip)
        _add_file_member(tar, 'anthias_assets/after.png', b'PNG')

    recover(archive)

    assert path.isdir(path.join(asset_dir, 'is-a-dir'))
    with open(path.join(asset_dir, 'is-a-file'), 'rb') as f:
        assert f.read() == b'keep'
    with open(path.join(asset_dir, 'flip'), 'rb') as f:
        assert f.read() == b'file first'
    with open(path.join(asset_dir, 'after.png'), 'rb') as f:
        assert f.read() == b'PNG'


def test_recover_skips_a_backslash_member(backup_home: str) -> None:
    """The whitelist reads ``\\`` as a separator; on disk it is part of
    one file name at the top of $HOME. Neither is written."""
    archive = path.join(backup_home, 'backslash.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets\\evil.png', b'X')

    recover(archive)

    assert _listing(backup_home) == [
        '.anthias',
        '.anthias/anthias.conf',
        'anthias_assets',
    ]


def _archive_with_big_asset(backup_home: str) -> str:
    archive = path.join(backup_home, 'big.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/clip.mp4', os.urandom(256_000))
        _add_file_member(tar, 'anthias_assets/after.png', b'PNG')
    return archive


def _truncate_tar(archive: str) -> None:
    """Cut the tar stream inside the big member and re-compress it, so
    the gzip stream is whole but the archive inside it is not."""
    with open(archive, 'rb') as f:
        raw = gzip.decompress(f.read())
    with open(archive, 'wb') as f:
        f.write(gzip.compress(raw[: len(raw) // 2]))


def _truncate_gzip(archive: str) -> None:
    """Cut the compressed stream itself."""
    with open(archive, 'rb') as f:
        data = f.read()
    with open(archive, 'wb') as f:
        f.write(data[: len(data) // 2])


def _corrupt_gzip_trailer(archive: str) -> None:
    """Flip the last byte of the gzip trailer (the ISIZE field), leaving
    the tar payload whole. Only a reader that checks the stream to its
    end notices."""
    with open(archive, 'rb') as f:
        data = bytearray(f.read())
    data[-1] ^= 0xFF
    with open(archive, 'wb') as f:
        f.write(bytes(data))


def _last_header_offset(raw: bytes) -> int:
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:  # NOSONAR
        return tar.getmembers()[-1].offset


def _rewrite_tar(archive: str, edit: Callable[[bytes], bytes]) -> None:
    with open(archive, 'rb') as f:
        raw = gzip.decompress(f.read())
    with open(archive, 'wb') as f:
        f.write(gzip.compress(edit(raw)))


def _cut_inside_last_header(archive: str) -> None:
    """End the tar stream part way through the last member's header,
    with the members before it whole: ``tarfile`` alone reads that as
    the end of the archive."""
    _rewrite_tar(archive, lambda raw: raw[: _last_header_offset(raw) + 100])


def _damage_last_header(archive: str) -> None:
    """Break the last member's header checksum, members before it whole."""

    def edit(raw: bytes) -> bytes:
        at = _last_header_offset(raw)
        return raw[:at] + b'\xff' + raw[at + 1 :]

    _rewrite_tar(archive, edit)


def _add_trailing_data(archive: str) -> None:
    """Follow a whole archive with more data than a restore will read
    past its end (a gzip bomb compresses this to a few KiB)."""
    _rewrite_tar(archive, lambda raw: raw + bytes(3 * 1024 * 1024))


@pytest.mark.parametrize(
    'truncate',
    [
        _truncate_tar,
        _truncate_gzip,
        _corrupt_gzip_trailer,
        _cut_inside_last_header,
        _damage_last_header,
        _add_trailing_data,
    ],
)
def test_recover_refuses_a_truncated_archive_before_writing(
    backup_home: str, truncate: Callable[[str], None]
) -> None:
    """An upload cut short fails as an invalid archive, and fails before
    anything on the device has changed."""
    with open(path.join(backup_home, '.anthias', 'anthias.conf'), 'wb') as f:
        f.write(b'[device]\n')
    archive = _archive_with_big_asset(backup_home)
    truncate(archive)
    before = _listing(backup_home)

    with pytest.raises((BackupRecoverError, tarfile.TarError)):
        recover(archive)

    assert _listing(backup_home) == before
    with open(path.join(backup_home, '.anthias', 'anthias.conf'), 'rb') as f:
        assert f.read() == b'[device]\n'


def test_tarfile_end_check_does_not_seek_back(
    backup_home: str, member_checks: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``tarfile`` pass checks the end of the archive with the block
    ``tarfile`` already read. Seeking back to it is usually served from
    the read buffer, but when that block straddled a buffer refill
    ``gzip`` rewinds and inflates the whole archive, media and all, once
    more. So the check must not seek at all."""
    if member_checks == 'rust':
        pytest.skip('the native restore does its own end check')
    archive = _archive_with_big_asset(backup_home)
    seeks_in_check: list[int] = []
    in_check = False
    real_seek = backup_helper._GzipBlockReader.seek
    real_check = backup_helper._check_tar_end

    def seek(self: Any, offset: int, whence: int = 0) -> int:
        # ``tell()`` is ``seek(0, SEEK_CUR)``, which does not move.
        if in_check and (offset, whence) != (0, os.SEEK_CUR):
            seeks_in_check.append(offset)
        return real_seek(self, offset, whence)

    def check(tar: tarfile.TarFile) -> None:
        nonlocal in_check
        in_check = True
        try:
            real_check(tar)
        finally:
            in_check = False

    monkeypatch.setattr(backup_helper._GzipBlockReader, 'seek', seek)
    monkeypatch.setattr(backup_helper, '_check_tar_end', check)

    recover(archive)

    assert seeks_in_check == []


def test_recover_refuses_an_upload_that_is_not_a_tar_gz(
    backup_home: str,
) -> None:
    archive = path.join(backup_home, 'junk.tar.gz')
    with open(archive, 'wb') as f:
        f.write(b'not a backup at all' * 100)

    with pytest.raises((BackupRecoverError, tarfile.TarError)):
        recover(archive)


def test_recover_skips_a_member_too_large_for_the_disk(
    backup_home: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A media file that would leave less than the reserve free is
    skipped before a byte of it is written, so a restore cannot fill the
    card. The settings are not held to the reserve."""
    monkeypatch.setattr(backup_helper, '_RESTORE_DISK_RESERVE_BYTES', 2**62)
    conf = path.join(backup_home, '.anthias', 'anthias.conf')
    with open(conf, 'wb') as f:
        f.write(b'[device]\n')
    archive = _archive_with_big_asset(backup_home)

    with caplog.at_level('WARNING', logger=backup_helper.__name__):
        recover(archive)

    assert os.listdir(path.join(backup_home, 'anthias_assets')) == []
    assert "too large to restore: 'anthias_assets/clip.mp4'" in caplog.text
    with open(conf, 'rb') as f:
        assert f.read() == b'[main]\n'


def test_recover_refuses_an_oversized_manifest(backup_home: str) -> None:
    archive = path.join(backup_home, 'manifest.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _add_file_member(
            tar,
            BACKUP_MANIFEST_NAME,
            b' ' * (backup_helper._MAX_MANIFEST_BYTES + 1),
        )
        _stage_legit_layout(tar)
    before = _listing(backup_home)

    with pytest.raises(BackupRecoverError, match='manifest'):
        recover(archive)

    assert _listing(backup_home) == before


def test_recover_restores_long_member_names(backup_home: str) -> None:
    """Names past the 100 bytes a plain tar header holds come in PAX or
    GNU long-name records; both restore like any other name."""
    pax_name = 'anthias_assets/' + 'p' * 200 + '.png'
    gnu_name = 'anthias_assets/' + 'g' * 200 + '.png'
    archive = path.join(backup_home, 'long.tar.gz')
    with tarfile.open(archive, 'w:gz', format=tarfile.PAX_FORMAT) as tar:
        _stage_legit_layout(tar)
        _add_file_member(tar, pax_name, b'PAX')
    with tarfile.open(archive, 'r:gz') as src:
        members = [(m, src.extractfile(m)) for m in src.getmembers()]
        payloads = {
            m.name: (f.read() if f is not None else None) for m, f in members
        }
    gnu_archive = path.join(backup_home, 'long-gnu.tar.gz')
    with tarfile.open(gnu_archive, 'w:gz', format=tarfile.GNU_FORMAT) as tar:
        for member, _ in members:
            data = payloads[member.name]
            tar.addfile(member, io.BytesIO(data) if data is not None else None)
        _add_file_member(tar, gnu_name, b'GNU')

    recover(gnu_archive)

    for name, body in ((pax_name, b'PAX'), (gnu_name, b'GNU')):
        with open(path.join(backup_home, name), 'rb') as f:
            assert f.read() == body


def test_backup_ships_only_runtime_files(backup_home: str) -> None:
    """A backup captures the runtime whitelist and nothing else. Config,
    DB, default-asset manifest, db backups and assets are kept; the
    SQLite sidecars, an SSL private key, the playback-stats log, an SSH
    key an operator tucked under ~/.anthias, and a stray file are all
    dropped."""
    a = path.join(backup_home, '.anthias')
    kept = {
        path.join(a, 'anthias.conf'): b'[main]\n',
        path.join(a, 'anthias.db'): b'DB',
        path.join(a, 'default_assets.yml'): b'assets: []\n',
        path.join(a, 'backups', 'dump.sqlite3'): b'DUMP',
        path.join(a, 'backups', 'dump.sqlite3.metadata'): b'{}',
        path.join(backup_home, 'anthias_assets', 'clip.mp4'): b'VIDEO',
    }
    dropped = {
        path.join(a, 'anthias.db-wal'): b'WAL',
        path.join(a, 'anthias.db-shm'): b'SHM',
        path.join(a, 'anthias.db-journal'): b'JOURNAL',
        path.join(a, 'ssl', 'key.pem'): b'PRIVKEY',
        # A multi-screen controller's CA, and a managed screen's
        # certificates: tied to this device, never in a backup.
        path.join(a, 'ssl', 'controller', 'ca.key'): b'CAKEY',
        path.join(a, 'ssl', 'controller', 'ca.crt'): b'CA',
        path.join(a, 'ssl', 'node', 'managed-client.crt'): b'CERT',
        path.join(a, 'playback-stats.log'): b'log',
        path.join(a, 'id_ed25519'): b'PRIVKEY',
        path.join(a, 'anthias.conf.tmp'): b'sidecar',
    }
    for p, data in {**kept, **dropped}.items():
        os.makedirs(path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(data)

    archive = create_backup(name='runtime-scope')
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        names = set(tar.getnames())

    for p in kept:
        rel = path.relpath(p, backup_home)
        assert rel in names, f'{rel} should be in the backup'
    for p in dropped:
        rel = path.relpath(p, backup_home)
        assert rel not in names, f'{rel} should NOT be in the backup'


def test_backup_never_walks_ssh_directory(backup_home: str) -> None:
    """~/.ssh sits outside the two backed-up directories, so a backup
    never even reaches the device's keys."""
    ssh_dir = path.join(backup_home, '.ssh')
    os.makedirs(ssh_dir)
    with open(path.join(ssh_dir, 'authorized_keys'), 'wb') as f:
        f.write(_OWNER_KEY)
    with open(path.join(ssh_dir, 'id_ed25519'), 'wb') as f:
        f.write(b'-----BEGIN OPENSSH PRIVATE KEY-----\n')
    with open(path.join(backup_home, '.anthias', 'anthias.conf'), 'w') as f:
        f.write('[main]\n')

    archive = create_backup(name='ssh-outside-scope')
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        names = tar.getnames()

    assert not [n for n in names if '.ssh' in n.split('/')]
    assert not [n for n in names if n.endswith('id_ed25519')]


# Version guard: a backup carries a manifest recording the schema it was
# made against. A restore refuses a backup from a newer release (whose
# data this system may not understand) and migrates an older one up.

_MIGRATE = 'anthias_server.lib.backup_helper._upgrade_restored_database'


def _add_manifest_member(tar: tarfile.TarFile, schema_version: int) -> None:
    manifest = {
        'format': 1,
        'anthias_version': '2026.9.0',
        'schema_version': schema_version,
        'created_at': '2026-09-20T00:00:00+00:00',
    }
    _add_file_member(
        tar, BACKUP_MANIFEST_NAME, json.dumps(manifest).encode('utf-8')
    )


def _write_backup_with_schema(archive: str, schema_version: int) -> None:
    # NOSONAR(python:S5042) — fixture builder, write mode.
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _add_manifest_member(tar, schema_version)
        _stage_legit_layout(tar)


def _require_schema() -> int:
    version = _current_schema_version()
    assert version is not None
    return version


def test_current_schema_version_matches_migration_files() -> None:
    """The schema version is the highest anthias_app migration number,
    read from disk without a database."""
    from anthias_server.app import migrations

    mig_dir = path.dirname(migrations.__file__)
    numbers = [
        int(f.split('_', 1)[0])
        for f in os.listdir(mig_dir)
        if f[:4].isdigit() and f.endswith('.py')
    ]
    assert _current_schema_version() == max(numbers)


def test_backup_writes_version_manifest(backup_home: str) -> None:
    """Every backup carries a manifest stamped with the current schema."""
    archive = create_backup(name='manifest-test')
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        assert BACKUP_MANIFEST_NAME in tar.getnames()
        fobj = tar.extractfile(BACKUP_MANIFEST_NAME)
        assert fobj is not None
        manifest = json.loads(fobj.read().decode('utf-8'))

    assert manifest['format'] == 1
    assert manifest['schema_version'] == _require_schema()
    assert isinstance(manifest['anthias_version'], str)


def test_manifest_is_not_written_to_disk(backup_home: str) -> None:
    """The manifest is metadata, not runtime state — a restore reads it
    for the version check but never extracts it under $HOME."""
    archive = create_backup(name='manifest-ondisk')
    recover(path.join(backup_home, static_dir, archive))

    assert not path.exists(path.join(backup_home, BACKUP_MANIFEST_NAME))


def test_recover_rejects_newer_backup(backup_home: str) -> None:
    """A backup whose schema is newer than this system is refused before
    anything is written, and the migration is not triggered."""
    archive = path.join(backup_home, 'newer.tar.gz')
    _write_backup_with_schema(archive, _require_schema() + 1)

    with (
        mock.patch(_MIGRATE) as migrate,
        pytest.raises(IncompatibleBackupError),
    ):
        recover(archive)

    migrate.assert_not_called()
    # Guard fired before extraction: nothing landed on disk.
    assert not path.exists(path.join(backup_home, '.anthias', 'anthias.conf'))


def test_recover_accepts_older_backup_and_migrates(backup_home: str) -> None:
    """An older backup is restored and its database migrated up."""
    archive = path.join(backup_home, 'older.tar.gz')
    _write_backup_with_schema(archive, max(_require_schema() - 1, 0))

    with mock.patch(_MIGRATE) as migrate:
        recover(archive)

    assert path.isfile(path.join(backup_home, '.anthias', 'anthias.conf'))
    migrate.assert_called_once()


# The ``assets`` table as the last pre-Django release created it.
_PRE_DJANGO_ASSETS_SCHEMA = (
    'CREATE TABLE assets(asset_id text primary key, name text, uri text, '
    'md5 text, start_date timestamp, end_date timestamp, duration text, '
    'mimetype text, is_enabled integer default 0, '
    'is_processing integer default 0, nocache integer default 0, '
    'play_order integer default 0, skip_asset_check integer default 0)'
)

# Runs the real post-restore migration in a child process, so it gets a
# Django configured against the restored file rather than the suite's
# test database. ENVIRONMENT flips to production only after settings are
# loaded, since _upgrade_restored_database() is a no-op under test.
_UPGRADE_RESTORED_DATABASE = """
import os

import django

django.setup()
os.environ['ENVIRONMENT'] = 'production'

from anthias_server.lib import backup_helper

backup_helper._upgrade_restored_database()
"""


def test_restored_pre_django_database_is_migrated(tmp_path: Path) -> None:
    """A backup from before Django managed the schema has ``assets`` but
    no migration records. A plain migrate stops at "table assets already
    exists"; ``fake_initial`` adopts the existing table, the same way
    bin/start_server.sh migrates at startup, and applies every later
    migration on top of it without losing the restored rows."""
    (tmp_path / '.anthias').mkdir()
    db = tmp_path / 'anthias.db'
    with sqlite3.connect(db) as conn:
        conn.execute(_PRE_DJANGO_ASSETS_SCHEMA)
        conn.execute(
            'INSERT INTO assets (asset_id, name, uri, mimetype, is_enabled) '
            "VALUES ('legacy-1', 'Legacy', 'https://example.com', "
            "'webpage', 1)"
        )
    conn.close()

    src = Path(backup_helper.__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, '-c', _UPGRADE_RESTORED_DATABASE],
        env={
            **os.environ,
            'ENVIRONMENT': 'test',
            'ANTHIAS_TEST_DB_PATH': str(db),
            'DJANGO_SETTINGS_MODULE': 'anthias_server.django_project.settings',
            'HOME': str(tmp_path),
            'PYTHONPATH': str(src),
        },
        check=True,
        capture_output=True,
        timeout=120,
    )

    with sqlite3.connect(db) as conn:
        applied = set(
            conn.execute(
                "SELECT name FROM django_migrations WHERE app = 'anthias_app'"
            )
        )
        columns = {row[1] for row in conn.execute('PRAGMA table_info(assets)')}
        rows = conn.execute(
            'SELECT asset_id, name, uri FROM assets'
        ).fetchall()
    conn.close()

    migrations = Path(src, 'anthias_server', 'app', 'migrations')
    assert applied == {(m.stem,) for m in migrations.glob('0*.py')}, (
        'every anthias_app migration should be recorded'
    )
    # Added by migrations after 0001_initial.
    assert {'is_reachable', 'play_days', 'metadata'} <= columns
    assert rows == [('legacy-1', 'Legacy', 'https://example.com')]


def test_recover_accepts_same_version_backup(backup_home: str) -> None:
    """A backup from the same schema restores cleanly."""
    archive = path.join(backup_home, 'same.tar.gz')
    _write_backup_with_schema(archive, _require_schema())

    with mock.patch(_MIGRATE):
        recover(archive)

    assert path.isfile(path.join(backup_home, '.anthias', 'anthias.conf'))


def test_recover_accepts_manifestless_legacy_backup(backup_home: str) -> None:
    """A pre-versioning backup (no manifest) predates every known schema,
    so it is accepted and migrated rather than rejected."""
    archive = path.join(backup_home, 'legacy.tar.gz')
    # NOSONAR(python:S5042) — fixture builder, write mode.
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)

    with mock.patch(_MIGRATE) as migrate:
        recover(archive)

    assert path.isfile(path.join(backup_home, '.anthias', 'anthias.conf'))
    migrate.assert_called_once()


def test_recover_lenient_when_local_schema_unknown(backup_home: str) -> None:
    """If this system can't read its own schema version, the guard must
    not block: it neither rejects a valid restore nor guesses. A
    would-be "newer" backup is accepted rather than wrongly refused."""
    archive = path.join(backup_home, 'unknown-local.tar.gz')
    _write_backup_with_schema(archive, 9999)

    with (
        mock.patch(
            'anthias_server.lib.backup_helper._current_schema_version',
            return_value=None,
        ),
        mock.patch(_MIGRATE),
    ):
        recover(archive)

    assert path.isfile(path.join(backup_home, '.anthias', 'anthias.conf'))


def test_backup_is_portable_across_deployments(tmp_path: Path) -> None:
    """A backup built on one deployment must restore on the other.

    Balena (data on a resin-data volume) and non-Balena (data on a host
    bind mount) both run with $HOME=/data and store the runtime under
    $HOME/.anthias and $HOME/anthias_assets, so every archive path is
    relative to $HOME — never an absolute or deployment-specific
    location. This simulates the two by using different absolute roots:
    build under one, restore under the other.
    """
    src_home = tmp_path / 'deployment_a'
    dst_home = tmp_path / 'deployment_b'
    for home in (src_home, dst_home):
        (home / '.anthias').mkdir(parents=True)
        (home / 'anthias_assets').mkdir(parents=True)
    (src_home / '.anthias' / 'anthias.conf').write_text('[main]\n')
    (src_home / '.anthias' / 'anthias.db').write_bytes(b'DB')
    (src_home / 'anthias_assets' / 'clip.mp4').write_bytes(b'VIDEO')

    with mock.patch.dict(os.environ, {'HOME': str(src_home)}):
        archive_name = create_backup(name='portable')
        archive_path = src_home / static_dir / archive_name
        with tarfile.open(archive_path) as tar:
            names = tar.getnames()
        # Nothing absolute or deployment-specific: only the manifest and
        # paths under the two runtime directories.
        assert all(not n.startswith('/') and not path.isabs(n) for n in names)
        assert all(
            n == BACKUP_MANIFEST_NAME
            or n.split('/')[0] in ('.anthias', 'anthias_assets')
            for n in names
        )
        moved = dst_home / archive_name
        shutil.copy(archive_path, moved)

    # Restore on the "other" deployment, rooted at a different absolute
    # path, and confirm the runtime lands correctly under it.
    with mock.patch.dict(os.environ, {'HOME': str(dst_home)}):
        recover(str(moved))

    assert (dst_home / '.anthias' / 'anthias.conf').is_file()
    assert (dst_home / '.anthias' / 'anthias.db').is_file()
    assert (dst_home / 'anthias_assets' / 'clip.mp4').is_file()


def test_manifest_carries_no_deployment_identifier(backup_home: str) -> None:
    """The version manifest describes the release, not the deployment, so
    a Balena backup and a non-Balena backup of the same version are
    interchangeable — no balena/resin/host-user keys leak in."""
    archive = create_backup(name='manifest-neutral')
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        fobj = tar.extractfile(BACKUP_MANIFEST_NAME)
        assert fobj is not None
        manifest = json.loads(fobj.read().decode('utf-8'))

    assert set(manifest) == {
        'format',
        'anthias_version',
        'schema_version',
        'created_at',
    }


# SQLite file-set consistency. The database is three files on disk —
# ``anthias.db`` plus a ``-wal`` tail and its ``-shm`` index — and only
# the main file is runtime state. Shipping or landing the sidecars
# alongside a *different* main file is how a restore ended as
# ``DatabaseError: database disk image is malformed`` on the first read
# after it (Sentry ANTHIAS-67/68).


def _write_wal_database(db_path: str, marker: str) -> None:
    """Create a WAL-mode SQLite database holding one marker row."""
    os.makedirs(path.dirname(db_path), exist_ok=True)
    for suffix in ('', '-wal', '-shm', '-journal'):
        if path.exists(db_path + suffix):
            os.remove(db_path + suffix)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE marker (value TEXT)')
        conn.execute('INSERT INTO marker VALUES (?)', (marker,))
        conn.commit()
    finally:
        conn.close()


def _read_marker(db_path: str) -> str:
    conn = sqlite3.connect(db_path)
    try:
        return str(conn.execute('SELECT value FROM marker').fetchone()[0])
    finally:
        conn.close()


def _write_into_the_wal(db_path: str, marker: str) -> sqlite3.Connection:
    """Commit ``marker`` so it lands in the ``-wal`` and stays there.

    SQLite checkpoints and deletes the sidecars when the *last*
    connection closes, so reproducing a live write-ahead log needs a
    connection that outlives the write — exactly like the three
    processes that hold this file open on a device. The caller closes
    the returned connection.
    """
    holder = sqlite3.connect(db_path)
    holder.execute('SELECT * FROM marker').fetchall()
    writer = sqlite3.connect(db_path)
    try:
        writer.execute('UPDATE marker SET value = ?', (marker,))
        writer.commit()
    finally:
        writer.close()
    assert path.getsize(db_path + '-wal') > 0
    return holder


def _shipped_marker(backup_home: str, archive: str, tmp_path: Path) -> str:
    """Read the marker out of the database an archive carries."""
    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        names = set(tar.getnames())
        assert '.anthias/anthias.db' in names
        assert not [n for n in names if _is_db_sidecar(n)]
        member = tar.extractfile('.anthias/anthias.db')
        assert member is not None
        shipped = tmp_path / 'shipped.db'
        shipped.write_bytes(member.read())
    return _read_marker(str(shipped))


def test_backup_ships_the_writes_still_in_the_wal(
    backup_home: str, tmp_path: Path
) -> None:
    """The archive carries the main database alone, and it carries the
    writes that were still in the WAL when the backup was taken.

    Shipping the ``-wal`` instead would make the archive a pair of
    files captured at two different instants — the inconsistency a
    restore then has to resolve, and cannot.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'before')
    holder = _write_into_the_wal(db_path, 'in-the-wal')
    try:
        archive = create_backup(name='wal-snapshot')
    finally:
        holder.close()

    assert _shipped_marker(backup_home, archive, tmp_path) == 'in-the-wal'


def test_backup_ships_the_wal_writes_past_a_pinned_reader(
    backup_home: str, tmp_path: Path
) -> None:
    """A reader pinned to an older snapshot is what blocks a checkpoint.
    The snapshot reads through the WAL instead, so it does not care."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'before')
    reader = sqlite3.connect(db_path, isolation_level=None)
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM marker').fetchall()
    holder = _write_into_the_wal(db_path, 'after-the-reader')
    try:
        archive = create_backup(name='pinned-reader')
    finally:
        reader.rollback()
        reader.close()
        holder.close()

    assert (
        _shipped_marker(backup_home, archive, tmp_path) == 'after-the-reader'
    )


def test_backup_ships_a_snapshot_not_the_live_file(
    backup_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the snapshot is taken, nothing that happens to the live file
    while the archive is built can reach the archive.

    Stands in for a checkpoint rewriting pages of ``anthias.db`` while
    ``tar`` is half way through reading it: the live file is clobbered
    right after the snapshot, and the archive must not notice.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'snapshotted')
    real_snapshot = backup_helper._snapshot_databases

    def snapshot_then_clobber(home: str, dest_dir: str) -> dict[str, str]:
        snapshots = real_snapshot(home, dest_dir)
        with open(db_path, 'wb') as f:
            f.write(b'torn' * 1024)
        return snapshots

    monkeypatch.setattr(
        backup_helper, '_snapshot_databases', snapshot_then_clobber
    )
    archive = create_backup(name='snapshot-isolation')

    assert _shipped_marker(backup_home, archive, tmp_path) == 'snapshotted'


def test_streamed_backup_ships_a_database_snapshot(
    backup_home: str, tmp_path: Path
) -> None:
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'before')
    holder = _write_into_the_wal(db_path, 'streamed')
    try:
        data = b''.join(stream_backup())
    finally:
        holder.close()

    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        names = tar.getnames()
        assert names.count('.anthias/anthias.db') == 1
        member = tar.extractfile('.anthias/anthias.db')
        assert member is not None
        shipped = tmp_path / 'streamed.db'
        shipped.write_bytes(member.read())
    assert _read_marker(str(shipped)) == 'streamed'


def test_backup_ships_the_legacy_db_alias_as_a_symlink(
    backup_home: str, tmp_path: Path
) -> None:
    """On an upgraded device ``.anthias/screenly.db`` is a symlink to
    ``anthias.db`` (bin/migrate_legacy_paths.sh). The archive carries
    the database once, as a snapshot under its canonical name, and the
    alias as the symlink it is, not as a second independent copy that
    a restore would land as a regular file and let diverge.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'before')
    os.symlink('anthias.db', path.join(backup_home, '.anthias', 'screenly.db'))
    holder = _write_into_the_wal(db_path, 'canonical')
    try:
        archive = create_backup(name='legacy-alias')
    finally:
        holder.close()

    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        names = tar.getnames()
        assert names.count('.anthias/anthias.db') == 1
        assert names.count('.anthias/screenly.db') == 1
        alias = tar.getmember('.anthias/screenly.db')
        assert alias.issym()
        assert alias.linkname == 'anthias.db'
    assert _shipped_marker(backup_home, archive, tmp_path) == 'canonical'


def test_backup_ships_a_database_it_cannot_snapshot_as_is(
    backup_home: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A file SQLite refuses to read is still shipped, not dropped, and
    the fallback is logged."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    with open(db_path, 'wb') as f:
        f.write(b'not a database' * 16)

    with caplog.at_level('WARNING', 'anthias_server.lib.backup_helper'):
        archive = create_backup(name='unsnapshottable')

    with tarfile.open(path.join(backup_home, static_dir, archive)) as tar:
        member = tar.extractfile('.anthias/anthias.db')
        assert member is not None
        assert member.read() == b'not a database' * 16
    assert 'Could not snapshot' in caplog.text


def test_backup_fails_rather_than_drop_the_wal_it_cannot_snapshot(
    backup_home: str,
) -> None:
    """The on-disk fallback is not a backup for a WAL database whose log
    still holds commits: the archive never carries the ``-wal``, so the
    main file alone would silently lose them. The backup fails instead,
    and leaves no half-written archive behind."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'checkpointed')
    holder = _write_into_the_wal(db_path, 'only-in-the-wal')
    try:
        with (
            mock.patch(
                'anthias_server.lib.backup_helper.sqlite3.connect',
                side_effect=sqlite3.OperationalError('database is locked'),
            ),
            pytest.raises(BackupSnapshotError),
        ):
            create_backup(name='wal-unsnapshottable')
    finally:
        holder.close()

    assert not path.exists(
        path.join(
            backup_home,
            static_dir,
            backup_archive_name('wal-unsnapshottable'),
        )
    )


def test_backup_falls_back_for_a_wal_database_with_an_empty_log(
    backup_home: str, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """With nothing in the ``-wal`` the main file is the whole database,
    so the on-disk fallback still applies to a WAL-mode file."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'checkpointed')
    assert not path.exists(db_path + '-wal')

    with (
        mock.patch(
            'anthias_server.lib.backup_helper.sqlite3.connect',
            side_effect=sqlite3.OperationalError('database is locked'),
        ),
        caplog.at_level('WARNING', 'anthias_server.lib.backup_helper'),
    ):
        archive = create_backup(name='wal-empty-fallback')

    assert 'Could not snapshot' in caplog.text
    assert _shipped_marker(backup_home, archive, tmp_path) == 'checkpointed'


def test_recover_clears_the_previous_databases_wal(backup_home: str) -> None:
    """A restore leaves no sidecar from the database it replaced.

    Without this the device's own ``-wal`` — frames belonging to the
    database that was there a second ago — sits next to the restored
    file and SQLite replays it on the next open.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')

    # The database the device is running, with a live (uncheckpointed)
    # write-ahead log.
    _write_wal_database(db_path, 'device')
    holder = _write_into_the_wal(db_path, 'device-uncommitted-to-main')
    try:
        with open(db_path + '-wal', 'rb') as f:
            stale_wal = f.read()
    finally:
        holder.close()

    # An archive built from a different database.
    _write_wal_database(db_path, 'from-the-archive')
    archive_name = create_backup(name='sidecar-clearing')
    archive = path.join(backup_home, static_dir, archive_name)

    # Put the device's stale log back where recover() will land on it.
    with open(db_path + '-wal', 'wb') as f:
        f.write(stale_wal)

    recover(archive)

    for suffix in ('-wal', '-shm', '-journal'):
        assert not path.exists(db_path + suffix), (
            f'{suffix} from the replaced database survived the restore'
        )
    assert _read_marker(db_path) == 'from-the-archive'


def test_recover_skips_a_sidecar_carried_by_an_older_archive(
    backup_home: str,
) -> None:
    """Archives written before the sidecars were dropped still carry
    them; a restore must not lay them down."""
    archive = path.join(backup_home, 'legacy-sidecars.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, '.anthias/anthias.db', b'DBDATA')
        _add_file_member(tar, '.anthias/anthias.db-wal', b'WALDATA')
        _add_file_member(tar, '.anthias/anthias.db-shm', b'SHMDATA')

    recover(archive)

    a = path.join(backup_home, '.anthias')
    assert path.isfile(path.join(a, 'anthias.db'))
    assert not path.exists(path.join(a, 'anthias.db-wal'))
    assert not path.exists(path.join(a, 'anthias.db-shm'))


def test_recover_keeps_a_media_file_named_like_a_sidecar(
    backup_home: str,
) -> None:
    """Only the database's own sidecars are skipped; a user asset that
    happens to share the name is content and is restored."""
    archive = path.join(backup_home, 'sidecar-named-asset.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, 'anthias_assets/anthias.db-wal', b'ASSET')

    recover(archive)

    assert path.isfile(
        path.join(backup_home, 'anthias_assets', 'anthias.db-wal')
    )


def test_is_db_sidecar_only_matches_the_config_dir_root() -> None:
    assert _is_db_sidecar('.anthias/anthias.db-wal')
    assert _is_db_sidecar('.screenly/screenly.db-shm')
    assert not _is_db_sidecar('anthias_assets/anthias.db-wal')
    assert not _is_db_sidecar('.anthias/backups/anthias.db-journal')


def test_recover_keeps_the_live_wal_when_the_archive_has_no_database(
    backup_home: str,
) -> None:
    """A restore only clears the sidecars of a database it replaced.

    An archive with no database member leaves the live one in place, and
    its WAL may hold the only copy of committed rows.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'before')
    holder = _write_into_the_wal(db_path, 'only-in-the-wal')
    try:
        archive = path.join(backup_home, 'no-database.tar.gz')
        with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
            _stage_legit_layout(tar)
            _add_file_member(tar, 'anthias_assets/clip.mp4', b'VIDEO')

        recover(archive)

        assert path.getsize(db_path + '-wal') > 0
        assert _read_marker(db_path) == 'only-in-the-wal'
    finally:
        holder.close()


def test_recover_fails_when_a_stale_sidecar_cannot_be_removed(
    backup_home: str,
) -> None:
    """A stale WAL that survives the restore will be replayed into the
    restored database, so the restore must not report success.

    The archive is left in place (``recover()`` removes it only on
    success) and the post-restore migrate never runs against the
    poisoned file.
    """
    a = path.join(backup_home, '.anthias')
    # A directory where the sidecar should be: remove() raises an
    # OSError other than FileNotFoundError.
    os.makedirs(path.join(a, 'anthias.db-wal', 'pinned'))
    archive = path.join(backup_home, 'stuck-sidecar.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, '.anthias/anthias.db', b'DBDATA')

    with (
        mock.patch(
            'anthias_server.lib.backup_helper._upgrade_restored_database'
        ) as upgrade,
        pytest.raises(OSError),
    ):
        recover(archive)

    upgrade.assert_not_called()
    assert path.isfile(archive)


def test_recover_clears_the_stale_wal_when_a_later_member_fails(
    backup_home: str, tmp_path: Path, member_checks: str
) -> None:
    """Extraction that fails after the database has been replaced still
    clears the replaced database's WAL before the error propagates;
    otherwise the next open replays it into the restored file."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    archived_db = str(tmp_path / 'archived.db')
    _write_wal_database(archived_db, 'from-the-archive')

    _write_wal_database(db_path, 'device')
    holder = _write_into_the_wal(db_path, 'device-wal')
    try:
        stale_wal = Path(db_path + '-wal').read_bytes()
    finally:
        holder.close()
    # Closing the last connection checkpoints the log away; put it back.
    Path(db_path + '-wal').write_bytes(stale_wal)

    archive = path.join(backup_home, 'fails-midway.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        tar.add(archived_db, arcname='.anthias/anthias.db')
        _add_file_member(tar, 'anthias_assets/after-the-db.bin', b'x')
        _add_file_member(tar, '.anthias/evil.sh', b'x')

    real_extract = tarfile.TarFile.extract

    def extract(
        self: tarfile.TarFile, member: tarfile.TarInfo, **kwargs: object
    ) -> None:
        # Matched by prefix, not by exact name: an asset is extracted
        # under a staging name and renamed into place, so the member
        # this sees is '.restore-<hex>.tmp', not the archived name.
        if member.name.startswith('anthias_assets/'):
            raise OSError('disk full')
        real_extract(self, member, **kwargs)  # type: ignore[arg-type]

    def log_skipped(*_args: object) -> None:
        raise OSError('disk full')

    # The Rust restore never calls tarfile; fail it from the callback it
    # makes for the member after the asset instead.
    failure = (
        mock.patch.object(backup_helper, '_log_skipped', log_skipped)
        if member_checks == 'rust'
        else mock.patch.object(tarfile.TarFile, 'extract', extract)
    )
    with (
        failure,
        mock.patch(
            'anthias_server.lib.backup_helper._upgrade_restored_database'
        ) as upgrade,
        pytest.raises(OSError, match='disk full'),
    ):
        recover(archive)

    upgrade.assert_not_called()
    for suffix in ('-wal', '-shm', '-journal'):
        assert not path.exists(db_path + suffix), (
            f'{suffix} from the replaced database survived a failed restore'
        )
    assert _read_marker(db_path) == 'from-the-archive'


def test_is_db_file_only_matches_the_config_dir_root() -> None:
    assert _is_db_file('.anthias/anthias.db')
    assert _is_db_file('.screenly/screenly.db')
    assert not _is_db_file('anthias_assets/anthias.db')
    assert not _is_db_file('.anthias/backups/anthias.db')


def test_recover_clears_the_canonical_wal_for_a_legacy_archive(
    backup_home: str, tmp_path: Path
) -> None:
    """A pre-rebrand archive lands ``.screenly/screenly.db`` on a device
    where that is a back-compat symlink to ``.anthias/anthias.db``
    (``bin/migrate_legacy_paths.sh``). Extraction writes through the
    links into the canonical file, so the stale WAL to clear is the
    canonical one, not one beside the alias.
    """
    a = path.join(backup_home, '.anthias')
    db_path = path.join(a, 'anthias.db')
    os.symlink('anthias.db', path.join(a, 'screenly.db'))
    os.symlink('.anthias', path.join(backup_home, '.screenly'))
    os.symlink('anthias_assets', path.join(backup_home, 'screenly_assets'))

    # The legacy archive's database, built off to the side.
    legacy_db = str(tmp_path / 'screenly.db')
    _write_wal_database(legacy_db, 'from-the-legacy-archive')

    # The device's database, with a live WAL that belongs to it alone.
    _write_wal_database(db_path, 'device')
    holder = _write_into_the_wal(db_path, 'device-wal')
    try:
        with open(db_path + '-wal', 'rb') as f:
            stale_wal = f.read()
    finally:
        holder.close()
    with open(db_path + '-wal', 'wb') as f:
        f.write(stale_wal)

    archive = path.join(backup_home, 'legacy-db.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        for directory in ('.screenly', 'screenly_assets'):
            info = tarfile.TarInfo(directory)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        tar.add(legacy_db, arcname='.screenly/screenly.db')

    recover(archive)

    assert path.isfile(db_path) and not path.islink(db_path)
    for suffix in ('-wal', '-shm', '-journal'):
        assert not path.exists(db_path + suffix), (
            f'canonical {suffix} survived a legacy-archive restore'
        )
    assert _read_marker(db_path) == 'from-the-legacy-archive'


def test_backup_falls_back_when_the_database_stays_locked(
    backup_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer holding the rollback journal's exclusive lock must cost
    the snapshot its timeout, not hang the backup.

    ``Connection.backup()`` alone retries SQLITE_BUSY indefinitely and
    ignores the connect ``timeout``; the archive has to fall back to the
    on-disk file once the timeout runs out.
    """
    monkeypatch.setattr(backup_helper, '_SNAPSHOT_TIMEOUT_S', 0.1)
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    conn = sqlite3.connect(db_path)
    conn.execute('CREATE TABLE marker (value TEXT)')
    conn.execute("INSERT INTO marker VALUES ('on-disk')")
    conn.commit()
    conn.close()

    writer = sqlite3.connect(db_path, isolation_level=None)
    writer.execute('BEGIN EXCLUSIVE')
    result: dict[str, str] = {}

    def run() -> None:
        result['archive'] = create_backup(name='locked-database')

    try:
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive(), 'backup blocked on a locked database'
    finally:
        writer.rollback()
        writer.close()

    archive = path.join(backup_home, static_dir, result['archive'])
    with tarfile.open(archive) as tar:
        assert tar.getnames().count('.anthias/anthias.db') == 1


def _archive_with_database(
    backup_home: str, tmp_path: Path, marker: str, *, wal: bool = True
) -> str:
    """An archive whose database holds ``marker``, built off to the side."""
    archived_db = str(tmp_path / f'archived-{marker}.db')
    if wal:
        _write_wal_database(archived_db, marker)
    else:
        conn = sqlite3.connect(archived_db)
        try:
            conn.execute('CREATE TABLE marker (value TEXT)')
            conn.execute('INSERT INTO marker VALUES (?)', (marker,))
            conn.commit()
        finally:
            conn.close()
    archive = path.join(backup_home, f'db-{marker}.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        tar.add(archived_db, arcname='.anthias/anthias.db')
    return archive


def test_recover_keeps_open_connections_working(
    backup_home: str, tmp_path: Path
) -> None:
    """Connections open on the live database before a restore still
    read and write it afterwards, and see the restored contents.

    The server holds one connection per worker thread, and Celery and
    the viewer hold their own. Writing the archived file over the live
    one and deleting its sidecars left those handles on a WAL index
    that was gone, so the first write after the restore broke them all
    with ``disk I/O error``.
    """
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    _write_wal_database(db_path, 'device')

    idle = sqlite3.connect(db_path)
    writer = sqlite3.connect(db_path)
    try:
        idle.execute('SELECT * FROM marker').fetchall()
        writer.execute("INSERT INTO marker VALUES ('before-restore')")
        writer.commit()

        recover(archive)

        # What _forget_restored_credentials does right after a restore.
        fresh = sqlite3.connect(db_path)
        try:
            fresh.execute("INSERT INTO marker VALUES ('after-restore')")
            fresh.commit()
        finally:
            fresh.close()

        for name, conn in (('idle', idle), ('writer', writer)):
            conn.execute('INSERT INTO marker VALUES (?)', (name,))
            conn.commit()
            rows = [r[0] for r in conn.execute('SELECT value FROM marker')]
            assert rows[:2] == ['restored', 'after-restore'], rows
            assert 'device' not in rows and 'before-restore' not in rows
    finally:
        idle.close()
        writer.close()


def test_recover_keeps_the_live_database_in_wal_mode(
    backup_home: str, tmp_path: Path
) -> None:
    """An archive from a device on the rollback journal is restored into
    a WAL database without switching it out of WAL under the
    connections that rely on it."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    archive = _archive_with_database(
        backup_home, tmp_path, 'from-rollback', wal=False
    )
    _write_wal_database(db_path, 'device')

    recover(archive)

    conn = sqlite3.connect(db_path)
    try:
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
    finally:
        conn.close()
    assert mode == 'wal'
    assert _read_marker(db_path) == 'from-rollback'


def test_recover_leaves_no_staged_database_behind(
    backup_home: str, tmp_path: Path
) -> None:
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    _write_wal_database(db_path, 'device')

    recover(archive)

    leftovers = [
        name
        for name in os.listdir(path.join(backup_home, '.anthias'))
        if name.startswith('.restore-')
    ]
    assert leftovers == []


def test_recover_refuses_a_database_member_that_is_not_one(
    backup_home: str,
) -> None:
    """A database member that is not SQLite never replaces a working
    database."""
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'device')
    archive = path.join(backup_home, 'garbage-db.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        _add_file_member(tar, '.anthias/anthias.db', b'not a database')

    with pytest.raises(BackupRecoverError, match='not a database'):
        recover(archive)

    assert _read_marker(db_path) == 'device'
    assert not [
        name
        for name in os.listdir(path.join(backup_home, '.anthias'))
        if name.startswith('.restore-')
    ]


def test_recover_refuses_a_parent_swapped_while_sqlite_opens(
    backup_home: str,
    tmp_path: Path,
    member_checks: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite opens the live database by name, after the restore checked
    the path. A config dir swapped for a link to somewhere else in that
    gap is caught before a page is copied, and neither database is
    written."""
    config = path.join(backup_home, '.anthias')
    db_path = path.join(config, 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    _write_wal_database(db_path, 'device')
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    _write_wal_database(str(elsewhere / 'anthias.db'), 'elsewhere')

    connect = sqlite3.connect

    def swap_then_connect(database: str, *args: Any, **kwargs: Any) -> Any:
        if database == path.realpath(db_path) and not path.islink(config):
            os.rename(config, config + '-moved')
            os.symlink(elsewhere, config)
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', swap_then_connect)

    with pytest.raises(BackupRecoverError, match='changed while'):
        recover(archive)

    monkeypatch.setattr(sqlite3, 'connect', connect)
    assert _read_marker(str(elsewhere / 'anthias.db')) == 'elsewhere'
    assert _read_marker(path.join(config + '-moved', 'anthias.db')) == 'device'


def test_recover_gives_up_on_a_database_that_stays_locked(
    backup_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Connection.backup()`` retries a busy destination forever; the
    restore must stop at its timeout and leave the database as it was.
    """
    monkeypatch.setattr(backup_helper, '_RESTORE_TIMEOUT_S', 0.2)
    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    conn = sqlite3.connect(db_path)
    conn.execute('CREATE TABLE marker (value TEXT)')
    conn.execute("INSERT INTO marker VALUES ('device')")
    conn.commit()
    conn.close()

    writer = sqlite3.connect(db_path, isolation_level=None)
    writer.execute('BEGIN EXCLUSIVE')
    result: dict[str, BaseException] = {}

    def run() -> None:
        try:
            recover(archive)
        except BaseException as exc:
            result['error'] = exc

    try:
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive(), 'restore blocked on a locked database'
    finally:
        writer.rollback()
        writer.close()

    assert isinstance(result.get('error'), BackupRecoverError)
    assert _read_marker(db_path) == 'device'


def test_recover_keeps_sidecars_when_the_database_rename_fails(
    backup_home: str,
    tmp_path: Path,
    member_checks: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no live database, the extension renames the staged file into
    place after ``on_database`` returns. If that rename fails, nothing
    was replaced, so the sidecars beside the target are left alone."""
    if member_checks != 'rust':
        pytest.skip('the staged rename is the native extractor')
    config = path.join(backup_home, '.anthias')
    db_path = path.join(config, 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    # Not a database, so there is nothing to restore into through SQLite.
    with open(db_path, 'wb') as f:
        f.write(b'not a database')
    with open(db_path + '-wal', 'wb') as f:
        f.write(b'someone elses wal')

    extract = native_backup.extract

    def extract_with_a_racer(*args: Any, **kwargs: Any) -> Any:
        on_database = kwargs['on_database']

        def then_block_the_target(
            name: str, staged: bytes, target: bytes
        ) -> bool:
            consumed = on_database(name, staged, target)
            # Something takes the target before the rename lands.
            os.remove(db_path)
            os.makedirs(path.join(db_path, 'busy'))
            return bool(consumed)

        kwargs['on_database'] = then_block_the_target
        return extract(*args, **kwargs)

    fake = mock.Mock(wraps=native_backup)
    fake.ArchiveError = native_backup.ArchiveError
    fake.extract = extract_with_a_racer
    monkeypatch.setattr(backup_helper, '_native_restore', fake)

    with pytest.raises((BackupRecoverError, OSError)):
        recover(archive)

    with open(db_path + '-wal', 'rb') as wal:
        assert wal.read() == b'someone elses wal'


def test_recover_fails_on_a_swap_made_during_the_copy(
    backup_home: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The identities are checked again once the pages are copied, so a
    swap made while SQLite was writing fails the restore."""
    config = path.join(backup_home, '.anthias')
    db_path = path.join(config, 'anthias.db')
    archive = _archive_with_database(backup_home, tmp_path, 'restored')
    _write_wal_database(db_path, 'device')
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    _write_wal_database(str(elsewhere / 'anthias.db'), 'elsewhere')

    backup = sqlite3.Connection.backup

    class SwappingConnection(sqlite3.Connection):
        def backup(self, *args: Any, **kwargs: Any) -> None:
            backup(self, *args, **kwargs)
            os.rename(config, config + '-moved')
            os.symlink(elsewhere, config)

    connect = sqlite3.connect

    def connect_swapping(database: str, *args: Any, **kwargs: Any) -> Any:
        return connect(database, *args, factory=SwappingConnection, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', connect_swapping)

    with pytest.raises(BackupRecoverError, match='cannot vouch'):
        recover(archive)


@pytest.mark.parametrize('archived_wal', [False, True])
def test_recover_archive_with_a_different_page_size(
    backup_home: str, tmp_path: Path, archived_wal: bool
) -> None:
    """A database created with 1 KiB pages (older SQLite releases) is
    restored into a live WAL database with the default page size.

    SQLite refuses to back up into a WAL database across page sizes and
    reports it as "attempt to write a readonly database", which failed
    the whole restore.
    """
    archived_db = str(tmp_path / 'archived-small-pages.db')
    conn = sqlite3.connect(archived_db)
    try:
        conn.execute('PRAGMA page_size=1024')
        if archived_wal:
            conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE marker (value TEXT)')
        conn.execute("INSERT INTO marker VALUES ('small-pages')")
        conn.commit()
    finally:
        conn.close()
    assert backup_helper._sqlite_page_size(archived_db) == 1024
    archive = path.join(backup_home, 'db-small-pages.tar.gz')
    with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
        _stage_legit_layout(tar)
        tar.add(archived_db, arcname='.anthias/anthias.db')

    db_path = path.join(backup_home, '.anthias', 'anthias.db')
    _write_wal_database(db_path, 'device')
    live_page_size = backup_helper._sqlite_page_size(db_path)
    assert live_page_size != 1024

    reader = sqlite3.connect(db_path)
    try:
        reader.execute('SELECT * FROM marker').fetchall()
        recover(archive)
        rows = [r[0] for r in reader.execute('SELECT value FROM marker')]
        assert rows == ['small-pages']
        assert reader.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert reader.execute('PRAGMA page_size').fetchone()[0] == (
            live_page_size
        )
    finally:
        reader.close()

    leftovers = [
        name
        for name in os.listdir(path.join(backup_home, '.anthias'))
        if name.startswith('.restore-')
    ]
    assert leftovers == []


def test_sqlite_page_size_reads_65536_from_header(tmp_path: Path) -> None:
    db = str(tmp_path / 'big.db')
    conn = sqlite3.connect(db)
    try:
        conn.execute('PRAGMA page_size=65536')
        conn.execute('CREATE TABLE t (x)')
        conn.commit()
    finally:
        conn.close()
    assert backup_helper._sqlite_page_size(db) == 65536


def test_rewrite_page_size_rejects_an_invalid_size(tmp_path: Path) -> None:
    db = str(tmp_path / 'staged.db')
    conn = sqlite3.connect(db)
    try:
        conn.execute('CREATE TABLE t (x)')
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(BackupRecoverError):
        backup_helper._rewrite_page_size(db, 3000)


def _identity_db(file_path: str, rows: list[str] | None) -> None:
    """A SQLite file in WAL mode, like the live database; ``rows`` None
    means a schema from before ``device_identity`` existed."""
    conn = sqlite3.connect(file_path, isolation_level=None)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE assets (id INTEGER PRIMARY KEY)')
        if rows is not None:
            conn.execute(
                'CREATE TABLE device_identity (id INTEGER PRIMARY KEY, '
                'device_id TEXT NOT NULL, created_at TEXT NOT NULL)'
            )
            conn.executemany(
                'INSERT INTO device_identity VALUES (1, ?, ?)',
                [(row, '2026-01-01') for row in rows],
            )
    finally:
        conn.close()


def _identity_rows(file_path: str) -> list[str]:
    conn = sqlite3.connect(file_path)
    try:
        return [
            row[0]
            for row in conn.execute('SELECT device_id FROM device_identity')
        ]
    finally:
        conn.close()


@pytest.mark.parametrize(
    ('live', 'staged', 'expected'),
    [
        # Another device's backup: this device keeps its own id.
        (['this-device'], ['other-device'], ['this-device']),
        # This device had no id yet: drop the backup's, make a new one.
        ([], ['other-device'], []),
        # Live database from before the table: same as no id.
        (None, ['other-device'], []),
        # Backup from before the table: migrate creates it empty.
        (['this-device'], None, None),
    ],
)
def test_restore_copies_in_this_devices_id(
    tmp_path: Any,
    live: list[str] | None,
    staged: list[str] | None,
    expected: list[str] | None,
) -> None:
    """The id is swapped in the staged copy, so the live database never
    holds the backup's id (Celery's telemetry task reads it from another
    process while the restore runs)."""
    live_path = str(tmp_path / 'live.db')
    staged_path = str(tmp_path / 'staged.db')
    _identity_db(live_path, live)
    _identity_db(staged_path, staged)
    backup_helper._copy_into_live_database(staged_path, live_path, 'db')
    if expected is None:
        conn = sqlite3.connect(live_path)
        try:
            assert not backup_helper._has_table(conn, 'device_identity')
        finally:
            conn.close()
    else:
        assert _identity_rows(live_path) == expected


def test_restore_keeps_the_backups_id_when_the_live_one_is_unreadable(
    tmp_path: Any,
) -> None:
    """A failed read is not "no id": dropping the backup's id then would
    mint a new one for a device restoring its own backup."""
    staged_path = str(tmp_path / 'staged.db')
    _identity_db(staged_path, ['own-id'])
    dst = mock.MagicMock()
    dst.execute.side_effect = sqlite3.OperationalError('database is locked')
    backup_helper._keep_live_device_identity(staged_path, dst)
    assert _identity_rows(staged_path) == ['own-id']


@pytest.mark.django_db
def test_restore_of_an_older_backup_puts_this_devices_id_back(
    backup_home: str,
) -> None:
    """A backup from before ``device_identity`` drops this device's row
    and the migration recreates the table empty; the id must come back
    without relying on Redis."""
    from anthias_server.app.models import DeviceIdentity

    DeviceIdentity.objects.create(
        pk=DeviceIdentity.SINGLETON_PK, device_id='this-device'
    )
    device_id = backup_helper._live_device_id()
    assert device_id == 'this-device'
    DeviceIdentity.objects.all().delete()
    backup_helper._put_back_device_id(device_id)
    assert DeviceIdentity.objects.get().device_id == 'this-device'


@pytest.mark.django_db
def test_restore_puts_nothing_back_when_this_device_had_no_id() -> None:
    from anthias_server.app.models import DeviceIdentity

    backup_helper._put_back_device_id(backup_helper._live_device_id())
    assert not DeviceIdentity.objects.exists()


def test_recover_puts_the_device_id_back_only_when_a_database_came_back(
    backup_home: str,
) -> None:
    archive_name = create_backup()
    file_path = path.join(backup_home, static_dir, archive_name)
    with (
        mock.patch.object(
            backup_helper, '_live_device_id', return_value='this-device'
        ),
        mock.patch.object(backup_helper, '_put_back_device_id') as put_back,
    ):
        recover(file_path)
    # The fixture home has no database, so nothing was restored.
    put_back.assert_not_called()


def test_a_database_placed_as_is_drops_the_backups_id(
    tmp_path: Any,
) -> None:
    """With no database of its own, the device has no id to keep, so
    the backup's is dropped rather than reported as this device's. The
    file keeps its journal mode and the write lands in it, not in a
    -wal that the restore then clears."""
    db = str(tmp_path / 'placed.db')
    _identity_db(db, ['other-device'])
    backup_helper._drop_device_identity(db)
    assert not path.exists(db + '-wal') or path.getsize(db + '-wal') == 0
    assert _identity_rows(db) == []
    conn = sqlite3.connect(db)
    try:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    finally:
        conn.close()


def test_recover_with_no_live_database_drops_the_backups_id(
    backup_home: str,
) -> None:
    """End to end through ``recover()``: a backup whose database lands
    where there was none carries no device id."""
    db_dir = path.join(backup_home, '.anthias')
    os.makedirs(db_dir, exist_ok=True)
    db = path.join(db_dir, 'anthias.db')
    _identity_db(db, ['other-device'])
    archive_name = create_backup()
    file_path = path.join(backup_home, static_dir, archive_name)
    for suffix in ('', '-wal', '-shm'):
        if path.exists(db + suffix):
            os.remove(db + suffix)
    recover(file_path)
    assert _identity_rows(db) == []

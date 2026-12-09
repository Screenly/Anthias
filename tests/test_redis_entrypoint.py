"""The Redis entrypoint: an older image's AOF, and a damaged snapshot.

An older image persisted through an append-only file; this one runs
with it off, so redis-server ignores it. The entrypoint carries it over
into dump.rdb once, so a write that never reached a snapshot (the
telemetry device_id among them) survives the upgrade.

A damaged snapshot must not keep Redis down for good either.

Redis persists only through dump.rdb. A failing card can hand back a
damaged one, redis-server treats that as fatal at startup, and
`restart: always` puts it straight back into the same failure, so the
player loses its broker, its channel layer and the viewer command bus
until someone removes the file by hand.

docker/redis/entrypoint.sh runs before redis-server and moves the file
aside. These tests drive it against real on-disk layouts with the real
redis-check-rdb and redis-server (both installed in the test image),
and hand it `true` in place of the CMD. The upgrade tests write the old
layout with a real redis-server running the old image's flags.
"""

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / 'docker' / 'redis' / 'entrypoint.sh'
DOCKERFILE = REPO_ROOT / 'docker' / 'Dockerfile.redis.j2'

requires_redis_tools = pytest.mark.skipif(
    shutil.which('redis-check-rdb') is None,
    reason='redis-tools is not installed',
)
requires_redis_server = pytest.mark.skipif(
    shutil.which('redis-server') is None or shutil.which('redis-cli') is None,
    reason='redis-server is not installed',
)

MARKER = 'appendonly.migrated'


def _rdb(key: bytes, value: bytes) -> bytes:
    """A minimal valid RDB holding one string key.

    The trailing eight zero bytes mean "checksum disabled", which both
    redis-check-rdb and redis-server accept.
    """
    return (
        b'REDIS0009'
        + b'\xfe\x00'  # SELECTDB 0
        + b'\xfb\x01\x00'  # RESIZEDB: 1 key, 0 expires
        + b'\x00'  # string type
        + bytes([len(key)])
        + key
        + bytes([len(value)])
        + value
        + b'\xff'
        + b'\x00' * 8
    )


SNAPSHOT = _rdb(b'device_id', b'dev42')
# A snapshot cut short, the way a failing card hands one back.
DAMAGED = SNAPSHOT[:12]


def _run(data_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['sh', str(ENTRYPOINT), 'true', '--dir', str(data_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@requires_redis_tools
def test_a_healthy_snapshot_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / 'dump.rdb').write_bytes(SNAPSHOT)

    result = _run(tmp_path)

    assert result.returncode == 0
    assert result.stdout == ''
    assert (tmp_path / 'dump.rdb').read_bytes() == SNAPSHOT
    assert not (tmp_path / 'dump.rdb.corrupt').exists()


@requires_redis_tools
def test_a_damaged_snapshot_is_moved_aside(tmp_path: Path) -> None:
    (tmp_path / 'dump.rdb').write_bytes(DAMAGED)

    result = _run(tmp_path)

    assert result.returncode == 0
    assert 'starting with an empty dataset' in result.stdout
    assert not (tmp_path / 'dump.rdb').exists()
    assert (tmp_path / 'dump.rdb.corrupt').read_bytes() == DAMAGED


@requires_redis_tools
def test_only_the_latest_corrupt_copy_is_kept(tmp_path: Path) -> None:
    """Repeated failures must not pile copies up on a small card."""
    (tmp_path / 'dump.rdb.corrupt').write_bytes(b'old')
    (tmp_path / 'dump.rdb').write_bytes(DAMAGED)

    _run(tmp_path)

    assert (tmp_path / 'dump.rdb.corrupt').read_bytes() == DAMAGED


@requires_redis_server
def test_an_append_only_file_that_cannot_load_keeps_the_snapshot(
    tmp_path: Path,
) -> None:
    """A failed carry-over must not stop Redis from starting."""
    (tmp_path / 'dump.rdb').write_bytes(SNAPSHOT)
    aof_dir = tmp_path / 'appendonlydir'
    aof_dir.mkdir()
    (aof_dir / 'appendonly.aof.manifest').write_text('garbage')

    result = _run(tmp_path)

    assert result.returncode == 0
    assert 'could not carry the append-only file over' in result.stdout
    assert (tmp_path / 'dump.rdb').read_bytes() == SNAPSHOT
    assert not (tmp_path / MARKER).exists()


# -- Upgrading from the image that persisted through the AOF ----------
#
# That image ran with appendonly on, so dump.rdb was only a periodic
# snapshot and the newest writes, the telemetry device_id included,
# could be in appendonlydir/ alone. With appendonly off redis-server
# ignores that directory, so the entrypoint has to carry it over.


class _Redis:
    """A redis-server on a unix socket in a short temporary directory."""

    def __init__(self, data_dir: Path, *flags: str) -> None:
        self._socket_dir = tempfile.mkdtemp()
        self.socket = os.path.join(self._socket_dir, 'redis.sock')
        self.process = subprocess.Popen(
            [
                'redis-server',
                '--dir',
                str(data_dir),
                '--port',
                '0',
                '--unixsocket',
                self.socket,
                *flags,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 30
        while self.cli('PING') != 'PONG':
            assert self.process.poll() is None, 'redis-server exited'
            assert time.monotonic() < deadline, 'redis-server never answered'
            time.sleep(0.05)

    def cli(self, *command: str) -> str:
        return subprocess.run(
            ['redis-cli', '-s', self.socket, *command],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()

    def crash(self) -> None:
        """Stop the way a power cut does: no final snapshot."""
        self.process.kill()
        self.process.wait()
        shutil.rmtree(self._socket_dir)

    def stop(self) -> None:
        self.cli('SHUTDOWN', 'NOSAVE')
        self.process.wait(timeout=30)
        shutil.rmtree(self._socket_dir)


def _old_image(data_dir: Path) -> _Redis:
    """The flags the AOF-persisting image ran redis-server with."""
    return _Redis(
        data_dir,
        '--appendonly',
        'yes',
        '--save',
        '3600 1',
        '--save',
        '300 100',
        '--save',
        '60 10000',
    )


def _new_image_get(data_dir: Path, key: str) -> str:
    """What this image's redis-server reads back for ``key``."""
    redis = _Redis(data_dir, '--appendonly', 'no', '--save', '')
    try:
        return redis.cli('GET', key)
    finally:
        redis.stop()


@requires_redis_server
def test_redis_alone_would_lose_a_write_only_in_the_aof(
    tmp_path: Path,
) -> None:
    """The failure the carry-over exists for, without the entrypoint."""
    old = _old_image(tmp_path)
    old.cli('SET', 'device_id', 'dev42')
    old.crash()

    assert _new_image_get(tmp_path, 'device_id') == ''


@requires_redis_server
def test_a_write_only_in_the_aof_survives_the_upgrade(
    tmp_path: Path,
) -> None:
    old = _old_image(tmp_path)
    old.cli('SET', 'device_id', 'dev42')
    old.crash()
    assert not (tmp_path / 'dump.rdb').exists()

    result = _run(tmp_path)

    assert result.returncode == 0
    assert 'carried the append-only file over' in result.stdout
    assert _new_image_get(tmp_path, 'device_id') == 'dev42'
    # Kept for a rollback to the image that wrote it.
    assert (tmp_path / 'appendonlydir' / 'appendonly.aof.manifest').exists()


@requires_redis_server
def test_the_aof_supersedes_a_stale_snapshot(tmp_path: Path) -> None:
    old = _old_image(tmp_path)
    old.cli('SET', 'device_id', 'dev41')
    assert old.cli('SAVE') == 'OK'
    old.cli('SET', 'device_id', 'dev42')
    old.crash()

    _run(tmp_path)

    assert _new_image_get(tmp_path, 'device_id') == 'dev42'


@requires_redis_server
def test_the_aof_is_carried_over_once(tmp_path: Path) -> None:
    """Later writes live in dump.rdb; the old AOF must not overwrite them."""
    old = _old_image(tmp_path)
    old.cli('SET', 'device_id', 'dev42')
    old.crash()
    _run(tmp_path)

    new = _Redis(tmp_path, '--appendonly', 'no', '--save', '')
    new.cli('SET', 'device_id', 'dev43')
    assert new.cli('SAVE') == 'OK'
    new.stop()

    result = _run(tmp_path)

    assert result.stdout == ''
    assert _new_image_get(tmp_path, 'device_id') == 'dev43'


@requires_redis_server
def test_an_aof_written_after_a_rollback_is_carried_over_again(
    tmp_path: Path,
) -> None:
    old = _old_image(tmp_path)
    old.cli('SET', 'device_id', 'dev42')
    old.crash()
    _run(tmp_path)
    marker = tmp_path / MARKER
    past = marker.stat().st_mtime - 10
    os.utime(marker, (past, past))

    rolled_back = _old_image(tmp_path)
    rolled_back.cli('SET', 'device_id', 'dev43')
    rolled_back.crash()

    result = _run(tmp_path)

    assert 'carried the append-only file over' in result.stdout
    assert _new_image_get(tmp_path, 'device_id') == 'dev43'


def test_a_first_start_with_no_snapshot_is_a_no_op(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.returncode == 0
    assert result.stdout == ''
    assert list(tmp_path.iterdir()) == []


def test_the_image_runs_the_entrypoint_before_redis() -> None:
    source = DOCKERFILE.read_text()

    copied = re.search(
        r'^COPY .*docker/redis/entrypoint\.sh (\S+)$',
        source,
        re.MULTILINE,
    )
    assert copied is not None, 'the entrypoint is not copied into the image'
    assert re.search(
        rf'^ENTRYPOINT \["{re.escape(copied.group(1))}"\]$',
        source,
        re.MULTILINE,
    ), 'the copied entrypoint is not the ENTRYPOINT'
    assert os.access(ENTRYPOINT, os.X_OK)

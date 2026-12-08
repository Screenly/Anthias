"""A damaged snapshot must not keep Redis down for good.

Redis persists only through dump.rdb. A failing card can hand back a
damaged one, redis-server treats that as fatal at startup, and
`restart: always` puts it straight back into the same failure, so the
player loses its broker, its channel layer and the viewer command bus
until someone removes the file by hand.

docker/redis/entrypoint.sh runs before redis-server and moves the file
aside. These tests drive it against real on-disk layouts with the real
redis-check-rdb (from redis-tools, installed in the test image), and
hand it `true` in place of redis-server, so no server is started.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / 'docker' / 'redis' / 'entrypoint.sh'
DOCKERFILE = REPO_ROOT / 'docker' / 'Dockerfile.redis.j2'

requires_redis_tools = pytest.mark.skipif(
    shutil.which('redis-check-rdb') is None,
    reason='redis-tools is not installed',
)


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


@requires_redis_tools
def test_a_leftover_append_only_file_is_left_alone(tmp_path: Path) -> None:
    """The AOF an older image wrote is kept for a rollback to it.

    Redis ignores it with appendonly off, and a rollback to the image
    that wrote it would otherwise start from an empty dataset.
    """
    (tmp_path / 'dump.rdb').write_bytes(SNAPSHOT)
    aof_dir = tmp_path / 'appendonlydir'
    aof_dir.mkdir()
    (aof_dir / 'appendonly.aof.manifest').write_text('garbage')

    result = _run(tmp_path)

    assert result.returncode == 0
    assert (aof_dir / 'appendonly.aof.manifest').read_text() == 'garbage'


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

"""Time a backup restore and measure its peak memory, Python vs Rust.

Builds a backup archive the shape of a real one (a config dir and a
media library of incompressible files, gzip level 1 like
``backup_helper``), then restores it into a scratch $HOME with
``backup_helper.recover()``, once per run and implementation, each in a
fresh process. Reports the wall time and the peak RSS of each restore,
next to the RSS of a process that only imports the same modules.

Run it where the server runs (the server container on a device, or a
checkout with ``uv sync --group test``):

    python3 rust/scripts/bench_restore.py --assets 8 --asset-kb 65536

``--src`` points at another checkout's ``src/``, to measure a different
version the same way (the tarfile restore on master, for instance).
The scratch space needs room for the archive and two copies of the
library; ``--tmp`` picks where it goes (the default is the system temp
dir, which is RAM on some boards).
"""

import argparse
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / 'src'

_CHILD = """
import json, resource, sys, time
sys.path.insert(0, sys.argv[1])
from anthias_server.lib import backup_helper
started = time.perf_counter()
if sys.argv[2] != 'import':
    backup_helper.recover(sys.argv[2])
print(json.dumps({
    'seconds': time.perf_counter() - started,
    'rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
}))
"""


def _build_archive(path: Path, assets: int, asset_kb: int) -> int:
    """Write the archive; returns the bytes of media it holds."""
    chunk = 1024 * 1024
    with tarfile.open(path, 'w:gz', compresslevel=1) as tar:  # NOSONAR
        for directory in ('.anthias', 'anthias_assets'):
            info = tarfile.TarInfo(directory)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        conf = b'[main]\n'
        info = tarfile.TarInfo('.anthias/anthias.conf')
        info.size = len(conf)
        tar.addfile(info, io.BytesIO(conf))
        for index in range(assets):
            info = tarfile.TarInfo(f'anthias_assets/{index:04d}.mp4')
            info.size = asset_kb * 1024
            reader = io.BufferedReader(_Random(info.size), buffer_size=chunk)
            tar.addfile(info, reader)
    return assets * asset_kb * 1024


class _Random(io.RawIOBase):
    """``size`` bytes of incompressible data, like encoded video."""

    def __init__(self, size: int) -> None:
        self._left = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        n = min(len(buffer), self._left)
        buffer[:n] = os.urandom(n)
        self._left -= n
        return n


def _run(
    src: Path, scratch: Path, archive: Path | None, native: bool
) -> tuple[float, int]:
    """One restore (or, with no archive, just the imports) in a fresh
    process. Returns (seconds, peak RSS in KiB)."""
    home = scratch / 'home'
    shutil.rmtree(home, ignore_errors=True)
    (home / '.anthias').mkdir(parents=True)
    (home / 'anthias_assets').mkdir()
    target = 'import'
    if archive is not None:
        # recover() deletes the archive it restored.
        copy = scratch / 'upload.tar.gz'
        shutil.copyfile(archive, copy)
        target = str(copy)
    env = dict(os.environ, HOME=str(home), ENVIRONMENT='test')
    if native:
        env.pop('ANTHIAS_NATIVE_DISABLE', None)
    else:
        env['ANTHIAS_NATIVE_DISABLE'] = 'backup'
    env.setdefault(
        'DJANGO_SETTINGS_MODULE', 'anthias_server.django_project.settings'
    )
    # The operator picks --src on their own machine to time that
    # checkout; it's handed over as one argv item, with no shell, and
    # main() has already checked it is an Anthias src/ tree.
    child = subprocess.run(  # NOSONAR
        [sys.executable, '-c', _CHILD, str(src), target],
        env=env,
        capture_output=True,
        check=False,
    )
    if child.returncode != 0:
        raise SystemExit(f'restore failed:\n{child.stderr.decode()}')
    result = json.loads(child.stdout)
    return result['seconds'], result['rss_kib']


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--assets', type=int, default=8)
    parser.add_argument('--asset-kb', type=int, default=64 * 1024)
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--src', type=Path, default=_SRC)
    parser.add_argument('--tmp', type=Path, default=None)
    parser.add_argument('--only', choices=('python', 'rust'), default=None)
    args = parser.parse_args()
    args.src = args.src.resolve()
    if not (
        args.src / 'anthias_server' / 'lib' / 'backup_helper.py'
    ).is_file():
        parser.error(f'--src {args.src} is not an Anthias src/ directory')

    with tempfile.TemporaryDirectory(dir=args.tmp) as tmp:
        scratch = Path(tmp)
        archive = scratch / 'backup.tar.gz'
        started = time.perf_counter()
        media = _build_archive(archive, args.assets, args.asset_kb)
        print(
            f'archive: {args.assets} x {args.asset_kb} KiB, '
            f'{archive.stat().st_size / 2**20:.0f} MiB compressed '
            f'(built in {time.perf_counter() - started:.0f} s)'
        )
        implementations = [('python', False), ('rust', True)]
        if args.only:
            implementations = [i for i in implementations if i[0] == args.only]
        for label, native in implementations:
            _seconds, baseline = _run(args.src, scratch, None, native)
            runs = [
                _run(args.src, scratch, archive, native)
                for _ in range(args.runs)
            ]
            times = [seconds for seconds, _ in runs]
            peak = max(rss for _, rss in runs)
            print(
                f'{label}: restore {statistics.median(times):.2f} s median '
                f'(min {min(times):.2f}, max {max(times):.2f}, '
                f'{media / 2**20 / statistics.median(times):.0f} MiB/s); '
                f'peak RSS {peak / 1024:.1f} MiB '
                f'(imports alone {baseline / 1024:.1f} MiB)'
            )
    return 0


if __name__ == '__main__':
    sys.exit(main())

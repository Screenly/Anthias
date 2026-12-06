"""Check an installed anthias_native wheel on the machine it runs on.

Imports the extension, compares every Rust function with its Python
counterpart over a generated set of inputs, and times both, then restores
a small archive with hostile members into a scratch directory. CI runs it
against each cross-compiled wheel, natively or under QEMU; on a real
board it is the quickest way to see that the wheel works there:

    python3 rust/scripts/check_wheel.py

It needs only the wheel and this checkout (for the Python versions under
src/), not Django or the rest of the server's dependencies. Exits 1 on
any mismatch.
"""

import importlib
import io
import itertools
import os
import platform
import sys
import tarfile
import tempfile
import timeit
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

_SRC = Path(__file__).resolve().parents[2] / 'src'

_SEGMENTS = (
    '',
    '.',
    '..',
    '.anthias',
    '.screenly',
    'anthias_assets',
    'screenly_assets',
    'backups',
    'anthias.db',
    'anthias.conf',
    'ssl',
    'key.pem',
    'fête.png',
    'anthias.db-wal',
    '\udcff',
)


def _names() -> Iterator[str]:
    for depth in (1, 2, 3):
        for parts in itertools.product(_SEGMENTS, repeat=depth):
            for separator in ('/', '\\'):
                yield separator.join(parts)
                yield '/' + separator.join(parts)


def _per_call_us(check: Callable[[str], bool], names: list[str]) -> float:
    runs = timeit.repeat(
        lambda: [check(name) for name in names], number=5, repeat=3
    )
    return min(runs) / 5 / len(names) * 1e6


def _python_module(name: str) -> ModuleType:
    """Import a pure-Python counterpart straight from this checkout."""
    sys.path.insert(0, str(_SRC))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(_SRC))


def main() -> int:
    anthias_native = importlib.import_module('anthias_native')
    extension = importlib.import_module('anthias_native.anthias_native')
    pairs = [
        (
            _python_module('anthias_server.lib.backup_paths'),
            importlib.import_module('anthias_native.backup'),
            'backup',
        )
    ]
    print(f'anthias_native {anthias_native.__version__}')
    print(f'  extension: {extension.__file__}')
    print(
        f'  machine:   {platform.machine()} / Python {sys.version.split()[0]}'
    )

    names = list(dict.fromkeys(_names()))
    failed = False
    checks = [
        (python, rust, f'{label}.{check}')
        for python, rust, label in pairs
        for check in (
            'is_runtime_member',
            'is_safe_member_name',
            'is_db_file',
            'is_db_sidecar',
            'is_asset_member',
        )
    ]
    for python, rust, check in checks:
        attribute = check.rsplit('.', 1)[1]
        python_check = getattr(python, attribute)
        rust_check = getattr(rust, attribute)
        mismatches = [n for n in names if python_check(n) != rust_check(n)]
        python_us = _per_call_us(python_check, names)
        rust_us = _per_call_us(rust_check, names)
        status = 'ok' if not mismatches else f'{len(mismatches)} MISMATCHES'
        print(
            f'{check}: {status} over {len(names)} names; '
            f'python {python_us:.2f} us/call, rust {rust_us:.2f} us/call'
        )
        for name in mismatches[:10]:
            print(f'  mismatch: {name!r}')
        failed = failed or bool(mismatches)
    restore_ok = _check_restore(pairs[0][1])
    print(f'backup.extract: {"ok" if restore_ok else "FAILED"}')
    return 1 if failed or not restore_ok else 0


def _check_restore(native_backup: ModuleType) -> bool:
    """Restore a small archive with a few hostile members, and check that
    exactly the safe ones were written."""
    members: list[tuple[str, bytes, bytes]] = [
        ('.anthias', tarfile.DIRTYPE, b''),
        ('.anthias/anthias.conf', tarfile.REGTYPE, b'[main]\n'),
        ('anthias_assets/a.png', tarfile.REGTYPE, b'PNG'),
        ('anthias_assets/link', tarfile.SYMTYPE, b''),
        ('../escape', tarfile.REGTYPE, b'X'),
        ('.anthias/key.pem', tarfile.REGTYPE, b'X'),
    ]
    with tempfile.TemporaryDirectory() as scratch:
        archive = os.path.join(scratch, 'backup.tar.gz')
        home = os.path.join(scratch, 'home')
        os.makedirs(os.path.join(home, 'anthias_assets'))
        with tarfile.open(archive, 'w:gz') as tar:  # NOSONAR
            for name, kind, data in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.size = len(data)
                info.linkname = (
                    '/etc/passwd' if kind == tarfile.SYMTYPE else ''
                )
                tar.addfile(info, io.BytesIO(data))
        skipped: list[str] = []
        stats = native_backup.extract(
            archive,
            home,
            skip=[],
            disk_reserve=0,
            on_skip=lambda name, _reason, _detail: skipped.append(name),
            on_database=lambda _name, _staged, _target: False,
        )
        written = sorted(
            os.path.relpath(os.path.join(root, name), home)
            for root, dirs, files in os.walk(home)
            for name in dirs + files
        )
    expected = [
        '.anthias',
        '.anthias/anthias.conf',
        'anthias_assets',
        'anthias_assets/a.png',
    ]
    return (
        written == expected
        and skipped == ['anthias_assets/link', '../escape', '.anthias/key.pem']
        and stats['files'] == 2
    )


if __name__ == '__main__':
    sys.exit(main())

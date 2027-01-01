"""The Rust and Python backup member checks must agree.

``tests/test_backup_helper.py`` runs the whole backup suite against both
implementations. This file compares them directly, over a generated set
of member names much larger than any hand-written list, and covers the
switch that picks between them.
"""

import importlib
import itertools
from collections.abc import Iterator
from typing import cast

import anthias_native
import pytest
from anthias_native import backup as native_backup

from anthias_common import native
from anthias_server.lib import backup_helper, backup_paths

# Path components chosen to hit every branch: both runtime roots under
# both names, whitelisted and non-whitelisted config entries, traversal
# and empty components, and names Rust sees differently from Python
# (non-ASCII, a lone surrogate from an undecodable tar name, NUL).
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
    'default_assets.yml',
    'screenly.db',
    'ssl',
    'key.pem',
    'anthias.db-wal',
    '.ssh',
    'fête.png',
    '\udcff',
    'a\x00b',
    ' ',
)
_SEPARATORS = ('/', '\\')
_AFFIXES = ('', '/', '\\', '//')


def _names() -> Iterator[str]:
    for depth in (1, 2, 3):
        for parts in itertools.product(_SEGMENTS, repeat=depth):
            yield '/'.join(parts)
    for parts in itertools.product(_SEGMENTS, repeat=2):
        for separator in _SEPARATORS:
            joined = separator.join(parts)
            for prefix, suffix in itertools.product(_AFFIXES, repeat=2):
                yield prefix + joined + suffix


_NAMES = tuple(dict.fromkeys(_names()))


def test_the_extension_is_the_abi3_build() -> None:
    # One wheel per architecture, not one per Python version.
    extension = importlib.import_module('anthias_native.anthias_native')
    assert extension.__file__ is not None
    assert extension.__file__.endswith('.abi3.so')
    assert anthias_native.__version__


def test_whitelists_match() -> None:
    assert native_backup.CONFIG_DIRS == backup_paths.CONFIG_DIRS
    assert native_backup.ASSET_DIRS == backup_paths.ASSET_DIRS
    assert set(native_backup.CONFIG_FILES) == backup_paths.CONFIG_FILES
    assert native_backup.CONFIG_SUBTREES == backup_paths.CONFIG_SUBTREES
    assert native_backup.DB_FILES == backup_paths.DB_FILES
    assert (
        native_backup.DB_SIDECAR_SUFFIXES == backup_paths.DB_SIDECAR_SUFFIXES
    )


def test_the_corpus_covers_both_answers() -> None:
    results = {backup_paths.is_safe_member_name(name) for name in _NAMES}
    assert results == {True, False}
    assert len(_NAMES) > 5000


@pytest.mark.parametrize(
    'check',
    [
        'is_runtime_member',
        'is_safe_member_name',
        'is_db_file',
        'is_db_sidecar',
        'is_asset_member',
    ],
)
def test_rust_matches_python(check: str) -> None:
    python_check = getattr(backup_paths, check)
    rust_check = getattr(native_backup, check)
    mismatches = [
        name for name in _NAMES if python_check(name) != rust_check(name)
    ]
    assert mismatches == []


@pytest.mark.parametrize(
    ('name', 'expected'),
    [
        ('anthias_assets/\udcff.png', True),
        ('.anthias/\udcff', False),
        ('anthias_assets/../.anthias/anthias.db', False),
        ('anthias_assets\\..\\..\\etc\\passwd', False),
        ('/anthias_assets/x.png', False),
        ('\\anthias_assets\\x.png', False),
        ('.anthias/ssl/node/key.pem', False),
        ('.anthias/anthias.db', True),
        ('anthias_assets/a\x00b.png', False),
    ],
)
def test_both_implementations_on_hostile_names(
    name: str, expected: bool
) -> None:
    assert backup_paths.is_safe_member_name(name) is expected
    assert native_backup.is_safe_member_name(name) is expected


def test_rust_rejects_a_non_string() -> None:
    with pytest.raises(TypeError):
        native_backup.is_safe_member_name(cast(str, b'.anthias/anthias.db'))


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (None, True),
        ('', True),
        ('images', True),
        ('backup', False),
        (' Backup ', False),
        ('images,backup', False),
        ('all', False),
        ('ALL', False),
    ],
)
def test_native_enabled(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool
) -> None:
    if value is None:
        monkeypatch.delenv(native.DISABLE_ENV, raising=False)
    else:
        monkeypatch.setenv(native.DISABLE_ENV, value)
    assert native.enabled('backup') is expected


def test_backup_helper_uses_rust_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(native.DISABLE_ENV, raising=False)
    assert backup_helper._load_member_checks() is native_backup


def test_backup_helper_falls_back_to_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(native.DISABLE_ENV, 'backup')
    assert backup_helper._load_member_checks() is backup_paths


def test_backup_helper_restores_with_rust_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(native.DISABLE_ENV, raising=False)
    assert backup_helper._load_native_restore() is native_backup


def test_backup_helper_restores_with_tarfile_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(native.DISABLE_ENV, 'backup')
    assert backup_helper._load_native_restore() is None

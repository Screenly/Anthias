"""The Rust restore extraction (``anthias_native.backup.scan``/``extract``).

``tests/test_backup_helper.py`` drives it through ``recover()`` alongside
the ``tarfile`` fallback. This file covers what only the Rust reader does:
it refuses damaged headers that ``tarfile`` quietly reads as the end of
the archive, caps the extension headers ``tarfile`` reads whole, and hands
undecodable names through unchanged.
"""

import gzip
import io
import os
import tarfile
from pathlib import Path

import pytest
from anthias_native import backup as native_backup

_BLOCK = 512


def _tar(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w', format=tarfile.GNU_FORMAT) as tar:
        for info, data in members:
            if data is not None:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return out.getvalue()


def _file(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    return tarfile.TarInfo(name), data


def _dir(name: str) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o755
    return info, None


def _write(tmp_path: Path, raw: bytes) -> str:
    archive = tmp_path / 'archive.tar.gz'
    archive.write_bytes(gzip.compress(raw))
    return str(archive)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / 'home'
    (home / '.anthias').mkdir(parents=True)
    (home / 'anthias_assets').mkdir()
    return home


class _Calls:
    def __init__(self) -> None:
        self.skipped: list[tuple[str, str, str]] = []
        self.databases: list[str] = []

    def on_skip(self, name: str, reason: str, detail: str) -> None:
        self.skipped.append((name, reason, detail))

    def on_database(self, name: str, staged: bytes, target: bytes) -> bool:
        self.databases.append(name)
        return False


def _extract(archive: str, home: Path, calls: _Calls) -> dict[str, int]:
    return native_backup.extract(
        archive,
        str(home),
        skip=['anthias-backup.json'],
        disk_reserve=0,
        on_skip=calls.on_skip,
        on_database=calls.on_database,
    )


def test_scan_lists_names_and_reads_wanted_members(tmp_path: Path) -> None:
    raw = _tar(
        _file('anthias-backup.json', b'{"format": 1}'),
        _dir('.anthias'),
        _dir('anthias_assets'),
        _file('anthias-device-keys.enc', b'K' * 100),
    )
    names, found = native_backup.scan(
        _write(tmp_path, raw),
        {
            'anthias-backup.json': 1024,
            'anthias-device-keys.enc': 10,
            'absent': 10,
        },
        ['anthias_assets', '.anthias', '.screenly'],
    )
    assert names == ['.anthias', 'anthias_assets']
    assert found == {
        'anthias-backup.json': b'{"format": 1}',
        'anthias-device-keys.enc': None,
    }


def test_extract_reports_what_it_wrote_and_skipped(
    tmp_path: Path, home: Path
) -> None:
    raw = _tar(
        _file('anthias-backup.json', b'{}'),
        _dir('.anthias'),
        _file('.anthias/anthias.conf', b'[main]\n'),
        _file('.anthias/anthias.db', b'DB'),
        _file('.anthias/anthias.db-wal', b'WAL'),
        _file('.anthias/key.pem', b'KEY'),
        _file('anthias_assets/a.png', b'PNG'),
    )
    calls = _Calls()
    stats = _extract(_write(tmp_path, raw), home, calls)

    assert stats == {'files': 3, 'directories': 1, 'bytes': 12, 'skipped': 2}
    assert calls.databases == ['.anthias/anthias.db']
    assert [(name, reason) for name, reason, _ in calls.skipped] == [
        ('.anthias/anthias.db-wal', 'sidecar'),
        ('.anthias/key.pem', 'unsafe'),
    ]
    assert (home / '.anthias' / 'anthias.db').read_bytes() == b'DB'


def test_extract_passes_undecodable_names_through(
    tmp_path: Path, home: Path
) -> None:
    """A name that is not UTF-8 is written with its bytes unchanged, and
    reaches Python as the surrogate-escaped string ``tarfile`` would
    give."""
    info = tarfile.TarInfo('anthias_assets/\udcff.png')
    raw_out = io.BytesIO()
    with tarfile.open(
        fileobj=raw_out, mode='w', errors='surrogateescape'
    ) as tar:
        info.size = 1
        tar.addfile(info, io.BytesIO(b'X'))
        bad = tarfile.TarInfo('.anthias/\udcff')
        bad.size = 1
        tar.addfile(bad, io.BytesIO(b'X'))
    calls = _Calls()
    _extract(_write(tmp_path, raw_out.getvalue()), home, calls)

    assert os.listdir(bytes(home / 'anthias_assets')) == [b'\xff.png']
    assert calls.skipped[0][0] == '.anthias/\udcff'


def test_a_header_cut_short_is_an_error(tmp_path: Path) -> None:
    """``tarfile`` reads a damaged or partial header after the first as
    the end of the archive and restores what came before. The Rust
    reader refuses the archive instead."""
    raw = _tar(_dir('.anthias'), _file('anthias_assets/a.png', b'PNG'))
    second_header = _BLOCK
    with pytest.raises(native_backup.ArchiveError, match='truncated'):
        native_backup.scan(
            _write(tmp_path, raw[: second_header + 100]), {}, []
        )


def test_a_bad_checksum_after_the_first_member_is_an_error(
    tmp_path: Path,
) -> None:
    raw = bytearray(_tar(_dir('.anthias'), _file('anthias_assets/a', b'A')))
    raw[_BLOCK] ^= 0xFF
    with pytest.raises(native_backup.ArchiveError, match='checksum'):
        native_backup.scan(_write(tmp_path, bytes(raw)), {}, [])


def test_an_oversized_long_name_is_refused_unread(tmp_path: Path) -> None:
    """A GNU long-name record is read into memory; one over the cap is
    refused before it is, so a gzip bomb dressed as a name cannot run
    the board out of RAM."""
    header = tarfile.TarInfo('././@LongLink')
    header.type = tarfile.GNUTYPE_LONGNAME
    header.size = 64 * 1024 * 1024
    block = header.tobuf(format=tarfile.GNU_FORMAT)
    raw = block + b'\0' * header.size
    with pytest.raises(native_backup.ArchiveError, match='too large'):
        native_backup.scan(_write(tmp_path, raw), {}, [])


def test_a_member_cut_short_leaves_nothing_behind(
    tmp_path: Path, home: Path
) -> None:
    raw = _tar(_file('anthias_assets/clip.mp4', os.urandom(4000)))
    calls = _Calls()
    with pytest.raises(native_backup.ArchiveError):
        _extract(_write(tmp_path, raw[:2000]), home, calls)
    assert os.listdir(home / 'anthias_assets') == []


def test_a_failing_database_callback_propagates(
    tmp_path: Path, home: Path
) -> None:
    def on_database(name: str, staged: bytes, target: bytes) -> bool:
        assert Path(os.fsdecode(staged)).read_bytes() == b'DB'
        raise RuntimeError('locked')

    raw = _tar(_file('.anthias/anthias.db', b'DB'))
    with pytest.raises(RuntimeError, match='locked'):
        native_backup.extract(
            _write(tmp_path, raw),
            str(home),
            skip=[],
            disk_reserve=0,
            on_skip=_Calls().on_skip,
            on_database=on_database,
        )
    assert os.listdir(home / '.anthias') == []


def test_a_missing_archive_is_an_os_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        native_backup.scan(str(tmp_path / 'missing.tar.gz'), {}, [])


def test_not_gzip_is_an_archive_error(tmp_path: Path) -> None:
    archive = tmp_path / 'plain.tar'
    archive.write_bytes(_tar(_dir('.anthias')))
    with pytest.raises(native_backup.ArchiveError):
        native_backup.scan(str(archive), {}, [])

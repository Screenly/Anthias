from pathlib import Path
from unittest import mock

import pytest

from anthias_common import device_helper

PI4_CPUINFO = """\
processor	: 0
BogoMIPS	: 108.00
Features	: fp asimd evtstrm crc32 cpuid
CPU implementer	: 0x41

processor	: 1
BogoMIPS	: 108.00

processor	: 2

processor	: 3

Hardware	: BCM2711
Revision	: c03114
Serial		: 100000004a4f5b8c
Model		: Raspberry Pi 4 Model B Rev 1.4
"""


def test_parse_cpu_info_extracts_fields() -> None:
    m = mock.mock_open(read_data=PI4_CPUINFO)
    with mock.patch('builtins.open', m):
        info = device_helper.parse_cpu_info()
    assert info['cpu_count'] == 4
    assert info['hardware'] == 'BCM2711'
    assert info['revision'] == 'c03114'
    assert info['serial'] == '100000004a4f5b8c'
    assert info['model'] == 'Raspberry Pi 4 Model B Rev 1.4'


def test_parse_cpu_info_minimal() -> None:
    m = mock.mock_open(read_data='processor : 0\n')
    with mock.patch('builtins.open', m):
        info = device_helper.parse_cpu_info()
    assert info['cpu_count'] == 1
    # No Hardware/Model/etc. → only cpu_count populated.
    assert 'hardware' not in info


def test_parse_cpu_info_skips_colonless_lines() -> None:
    # A colon-less line must be skipped entirely. Under the old
    # `except Exception: pass` fall-through, a colon-less line whose
    # token matched a captured key (here 'Model') fell through to the
    # capture block with `value` carried over from the previous line,
    # recording a bogus value ('abc123'); a leading colon-less capture
    # key could even leave `value` unbound and raise NameError.
    m = mock.mock_open(read_data='processor : 0\nSerial : abc123\nModel\n')
    with mock.patch('builtins.open', m):
        info = device_helper.parse_cpu_info()
    assert info['cpu_count'] == 1
    assert info['serial'] == 'abc123'
    # 'Model' had no value → skipped, not mis-recorded as 'abc123'.
    assert 'model' not in info


@pytest.mark.parametrize(
    'content,expected',
    [
        ('Raspberry Pi 5 Model B Rev 1.0', 'pi5'),
        ('Compute Module 5', 'pi5'),
        ('Raspberry Pi 4 Model B Rev 1.4', 'pi4'),
        ('Compute Module 4', 'pi4'),
        ('Raspberry Pi 3 Model B Plus', 'pi3'),
        ('Compute Module 3+', 'pi3'),
        ('Raspberry Pi 2 Model B', 'pi2'),
        ('Raspberry Pi Model B Plus Rev 1.2', 'pi1'),
    ],
)
def test_get_device_type_from_dt_model(content: str, expected: str) -> None:
    m = mock.mock_open(read_data=content)
    with mock.patch('builtins.open', m):
        assert device_helper.get_device_type() == expected


def test_get_device_type_falls_back_to_x86() -> None:
    with mock.patch(
        'builtins.open', side_effect=FileNotFoundError('no such file')
    ):
        assert device_helper.get_device_type() == 'x86'


def test_read_sysfs_tolerates_bytes_that_are_not_utf8(tmp_path: Path) -> None:
    # An unprogrammed DMI field read back as 0xff (Sentry ANTHIAS-27).
    vendor = tmp_path / 'sys_vendor'
    vendor.write_bytes(b'\xffAcme\n')

    assert device_helper._read_sysfs(str(vendor)) == '\ufffdAcme'


def test_read_sysfs_missing_file_is_empty(tmp_path: Path) -> None:
    assert device_helper._read_sysfs(str(tmp_path / 'nope')) == ''
